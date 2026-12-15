"""The ``keel`` command-line interface (thin; logic lives in the pure modules).

Subcommands
-----------
``keel version``                 print the version
``keel validate <project.yaml…>``  validate config(s) against the schema (CI gate)
``keel plan <project.yaml>``       render the backbone plan for a project (dry-run view)
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import importlib.util
import io as stdio
import json
import os
import re
import shlex
import shutil
import sys
import tempfile
import time
from collections.abc import Callable, Collection, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from . import (
    __version__,
    activity,
    agents,
    api_delegate,
    artifacts,
    branchscope,
    capture,
    captureverify,
    checkpoint,
    classify,
    closeorder,
    closure,
    consent,
    consentverify,
    contracts,
    delegate,
    delegaterun,
    doctor,
    dryrunverify,
    evidence,
    finish,
    fixloop,
    flows,
    gates,
    git,
    github,
    github_transport,
    guard,
    install,
    intake,
    jury,
    juryavail,
    ledger,
    lock,
    loop,
    mergeverify,
    project_commands,
    providerprobe,
    redaction,
    revertcheck,
    review,
    runcontrols,
    runtime,
    scaffold,
    scope,
    ship,
    standalone,
    status,
    stepverifier,
    swarm,
    swarm_worker,
    tdd,
    team,
    window,
    wizard,
    wizardrun,
    workspace,
)
from . import config as cfg
from . import findings as fnd
from . import orchestrator as orch
from . import providers as providers_mod
from .extensions import ExtensionError, load_extensions
from .gates import GateOutcome, GateSpec
from .model import DEFAULT_GATE_TIMEOUT_S, DEFAULT_JURY_TIMEOUT_S
from .runner import command_gate_runner, run_argv, run_command

#: Help text for the per-run ``--loop`` flag (#1165), shared by ``ship`` and ``plan``.
_LOOP_FLAG_HELP = (
    "run s4 as a bounded, gate-verified iteration loop for this run (knobs.loop): after "
    "each implement iteration the command gates run; green ends the loop, red starts the "
    "next iteration with the same brief plus the gate output, up to max_iterations. Wraps "
    "tdd phase B under implement_mode: tdd"
)

#: Help text for the per-run ``--tdd`` flag, shared by ``ship``, ``plan`` and
#: ``run-gates`` so the three cannot describe the same profile differently.
_TDD_FLAG_HELP = (
    "run s4 test-first for this run (implement_mode: tdd): a test-only commit carrying "
    "the issue's acceptance criteria, then the implementation, verified by the "
    "tdd-order gate at s8"
)


def _gate_status(outcome) -> str:
    """Operator-facing label for one gate outcome.

    `NOT-RUN` is deliberately not `ok`: an agentic gate the command-only runner never
    dispatched has produced no result, and showing it as a pass is what let a blocking
    review gate nobody executed read as green.
    """
    if outcome.not_run:
        return "NOT-RUN"
    if outcome.skipped:
        # Reached its runner and judged nothing (a jury with no CLI, #1369; a soft gate
        # that errored). Not `ok` either: nothing was checked.
        return "SKIPPED"
    if outcome.ok:
        return "ok"
    return "TIMEOUT" if outcome.timed_out else "FAIL"


#: Sentinel for a `--phases` value naming a phase keel has no gates for. Distinct from
#: `None`, which means "no scope: run every planned phase".
_PHASE_SCOPE_INVALID = frozenset({"\x00invalid"})


def _run_gate_phases(value: str | None) -> frozenset[str] | None:
    """Parse ``--phases``: ``None`` for no scope, a set, or :data:`_PHASE_SCOPE_INVALID`.

    Refused rather than silently narrowed, because a typo that scoped the run to nothing
    would report every gate ``not_run`` and exit 0 — a green answer from a run that
    checked nothing, which is the shape `--require-armed` exists to refuse elsewhere.
    """
    if value is None:
        return None
    names = frozenset(part.strip() for part in value.split(",") if part.strip())
    if not names or not names <= frozenset(gates.BACKBONE_PHASES):
        return _PHASE_SCOPE_INVALID
    return names


def _gate_runner(
    root: str,
    diff_text: str,
    *,
    command_cwd: str | None = None,
    command_env: dict[str, str] | None = None,
    jury_mode: str = "gating",
    timeout: int = DEFAULT_GATE_TIMEOUT_S,
    run_jury: bool = True,
    phases: frozenset[str] | None = None,
    posted_panel: tuple[bool, list[fnd.Finding]] | None = None,
    head_sha: str | None = None,
    base_facts: str | None = None,
    comment_rule: dict[str, Any] | None = None,
):
    """A gate runner that handles command gates plus the ``jury`` built-in (on the diff).

    ``base_facts`` is the PR's ``## Base facts`` section (#1570), read by
    :func:`_pr_base_facts`; the jury reads it ahead of the diff. ``comment_rule`` is
    :func:`keel.evidence.comment_consensus`'s record when the opt-in COMMENT-consensus
    rule is on (#1570).

    ``phases`` scopes the run the way ``run_jury`` scopes the panel: a spec whose phase
    is outside the set is reported ``not_run`` and its command is never executed. The s4
    loop judges only the guard and test phases (:data:`keel.loop.JUDGED_PHASES`) and
    defers the rest, but without this the runner still *paid* for a ``pre-merge`` Lego on
    every iteration and its red result was what made ``run-gates`` exit non-zero on an
    otherwise green one (#1172). ``None`` runs every planned phase, which is s8.

    ``timeout`` is the project's ``knobs.gate_timeout_s``; it covers any command spec
    that reached the runner without a resolved per-gate limit. The jury builtin reads
    its own budget off ``spec.timeout``, which ``plan_gates`` resolves from
    ``knobs.jury_timeout_s``. With ``run_jury`` false the jury is reported ``not_run``,
    exactly as the command runner reports an agentic gate: the s4 loop's per-iteration
    gate run (#1165) must not dispatch a cross-vendor panel on every iteration, and a
    seat nobody staffed is never recorded as a pass.
    """
    commands = command_gate_runner(
        root if command_cwd is None else command_cwd,
        timeout=timeout,
        env=command_env,
    )

    def run(spec: GateSpec):
        # Same shape the jury takes below, and the same reason: a gate this run is not
        # judging must be reported, never executed, and never recorded as a pass.
        # Every literal return is the full (ok, found, timed_out, not_run, skipped) shape
        # that `gates.run_gates` reads, so no two branches disagree on its length.
        if phases is not None and spec.phase not in phases:
            return True, [], False, True, False
        if spec.kind == "builtin" and spec.id == "jury":
            if not run_jury:
                return True, [], False, True, False
            if posted_panel is not None:
                # The head's panel already ran and posted (#1437): its verdict is this
                # gate's, read by the same two rules, and no second panel is convened.
                reused_ok, reused_found = posted_panel
                return reused_ok, reused_found, False, False, False
            jury_limit = spec.timeout if spec.timeout is not None else DEFAULT_JURY_TIMEOUT_S
            ok, found, timed_out = jury.run_gate(
                diff_text,
                cwd=root,
                mode=jury_mode,
                timeout=jury_limit,
                head_sha=head_sha,
                base_facts=base_facts,
                comment_rule=comment_rule,
            )
            # A jury that could not run (no CLI, empty diff) judged nothing: `SKIPPED`,
            # never `ok` (#1369).
            return ok, found, timed_out, False, jury.could_not_run(found)
        return commands(spec)

    return run


def _tdd_order_outcome(
    spec: GateSpec,
    config: cfg.ProjectConfig,
    root: str,
    *,
    gates_green: bool,
    head_ref: str = "HEAD",
) -> tuple[GateOutcome, tdd.OrderResult]:
    """Evaluate the pure ``tdd-order`` gate: git through the seam, the decision in core.

    The only I/O is two git reads — :func:`_ship_base_ref`'s exact lookup of the base ref,
    then one :func:`keel.git.commit_log`; parsing the log, matching the paths and deciding
    the verdict all live in :mod:`keel.tdd`, which is why the gate is unit-tested offline
    against commit lists instead of against a repository.

    **The range starts at the base ref every other gate diffs against** —
    :func:`_ship_base_ref`, not the bare local branch. keel cuts its worktrees from
    ``origin/<base>`` while the primary checkout's local branch lags, and ``<base>..HEAD``
    then begins below the branch point: somebody else's base commit became "this
    implementer's first commit", and a test-first branch was blocked for touching
    ``src/`` first (measured, #1227). ``--first-parent`` cannot drop such a commit, because
    the branch was cut on top of it. The bare name is also a short one, which a tag called
    ``main`` outranks — the class #1220 closed for the diff base.
    """
    result = tdd.check_order(
        tdd.parse_commits(
            git.commit_log(_ship_base_ref(config.base_branch, root), head_ref, cwd=root)
        ),
        test_globs=tdd.test_globs(config.policy_pack),
        gates_green=gates_green,
    )
    findings = [] if result.ok else [fnd.Finding("major", result.message, spec.id)]
    outcomes = gates.run_gates((spec,), lambda _spec: (result.ok, findings))
    return outcomes[0], result


def _posted_panel(
    args: argparse.Namespace,
    config: cfg.ProjectConfig,
    specs,
    transport,
    *,
    gating: bool,
    review_contract: dict[str, Any] | None = None,
    head_sha: str | None = None,
) -> tuple[gates.PanelReuse, tuple[bool, list[fnd.Finding]]] | None:
    """The jury verdict already posted for the head being certified, ready to reuse (#1437).

    s7 on a jury-panel tier runs the panel once and ``keel review --from-jury`` posts it;
    the jury *gate* in ``gates:`` used to convene a second paid panel for the same head,
    whose result nothing tied to the posted one. When the plan carries the jury gate, a
    pull request and a head are known, and the transport reads comments, this reads the
    pull request's comments with the evidence gate's fetch and takes the standing jury
    verdict exactly as ``keel merge`` will (:func:`keel.evidence.standing_jury_verdict`:
    trusted author, marker, the head or a head it covers, latest posted). When
    ``team.jury.comment_consensus`` is enabled (#1570), it also evaluates
    :func:`keel.evidence.comment_consensus` over the PR's comments, reviews, head, covered
    heads and title so the s8 ``jury`` gate and ``keel merge`` agree on a ``COMMENT`` panel.

    ``None`` — **convene the panel as before** — whenever any of that is missing, the
    comments cannot be read, no jury verdict stands for this head, or its summary is not
    one keel rendered. A read failure is never a pass: it is a run.
    """
    if not any(spec.kind == "builtin" and spec.id == gates.JURY_ID for spec in specs):
        return None
    pr = args.pr if args.pr is not None else args.ledger_pr
    head = head_sha if head_sha is not None else args.head_sha
    if pr is None or not head or transport.name != "gh" or not transport.supports("comments"):
        return None
    contract = review_contract or {}
    rule_enabled = gating and isinstance((contract.get("jury") or {}).get("comment_consensus"), int)
    try:
        owner_repo = _owner_repo(config)
        comments = _gh_json_list(
            ["repos", owner_repo, "issues", str(pr), "comments"], cwd=args.root
        )
        pull = _gh_json(["repos", owner_repo, "pulls", str(pr)], cwd=args.root)
        pull_head = pull.get("head") if isinstance(pull.get("head"), dict) else {}
        repo = pull_head.get("repo") if isinstance(pull_head.get("repo"), dict) else {}
        head_repo = repo.get("full_name") if isinstance(repo.get("full_name"), str) else None
        covered = _covered_heads(config, owner_repo, pr, head, cwd=args.root, head_repo=head_repo)
        reviews = (
            _gh_json_list(["repos", owner_repo, "pulls", str(pr), "reviews"], cwd=args.root)
            if rule_enabled
            else []
        )
    except (OSError, ValueError):
        return None
    standing = evidence.standing_jury_verdict(comments, head_sha=head, covered_heads=covered)
    if standing is None:
        return None
    pr_title = pull.get("title") if isinstance(pull.get("title"), str) else ""
    comment_rule = (
        evidence.comment_consensus(
            contract,
            comments,
            reviews,
            head_sha=head,
            covered_heads=covered,
            enforced=True,
            pr_title=pr_title,
        )
        if rule_enabled
        else None
    )
    result = jury.reuse_posted_verdict(
        str(standing.get("body") or ""), gating=gating, comment_rule=comment_rule
    )
    if result is None:
        return None
    comment_id = standing.get("id")
    url = standing.get("html_url")
    reuse = gates.PanelReuse(
        head_sha=evidence.verdict_head(standing),
        comment_id=comment_id
        if isinstance(comment_id, int) and not isinstance(comment_id, bool)
        else None,
        url=url if isinstance(url, str) and url else None,
    )
    return reuse, result


def _pr_base_facts(
    config: cfg.ProjectConfig, pr: int | None, *, root: str, transport=None
) -> str | None:
    """The PR's ``## Base facts`` section for the jury, or ``None`` (#1570).

    Read only when ``team.jury.base_facts`` is on and a pull request is known. Fail-soft:
    an unreadable pull request (or a transport that cannot read it) means the jury reads
    the diff alone, exactly as it did before the option existed — never a refused run.
    """
    if config.knobs.team.jury_base_facts is not True or pr is None:
        return None
    if transport is not None and transport.name != "gh":
        return None
    try:
        pull = _gh_json(["repos", _owner_repo(config), "pulls", str(pr)], cwd=root)
    except (OSError, ValueError):
        return None
    body = pull.get("body")
    return artifacts.base_facts_section(body if isinstance(body, str) else None)


def _run_planned_gates(
    specs,
    runner,
    *,
    config: cfg.ProjectConfig,
    root: str,
    phases: frozenset[str] | None = None,
    head_ref: str = "HEAD",
) -> tuple[list[GateOutcome], tdd.OrderResult | None]:
    """Run the planned gates, evaluating the deferred ``tdd-order`` gate last.

    Returns the outcomes plus the commit-order result, which the ledger records as the
    run's two s4 phases. ``None`` when the run is not in ``tdd`` mode — there were no
    phases, which is not the same as phases nobody could identify.
    """
    now, later = gates.split_deferred(specs)
    # A jury that could not run, planned alone, judged nothing: it blocks (#1369).
    outcomes = gates.lone_jury_cannot_judge(now, gates.run_gates(now, runner))
    # A plan with nothing to judge blocks, naming `gates:` (#1364). Zero gates used to
    # print nothing and exit 0, and a dry `keel ship` said MERGE for a run `keel merge`
    # then refused. Appended here, the one path `run-gates` and `ship` share, so both
    # read it; `--gate-result` cannot clear it, because it names no planned gate.
    empty = gates.nothing_to_judge(specs)
    if empty is not None:
        outcomes.append(empty)
    if not later:
        return outcomes, None
    # The other gates' verdict *is* the "last gate run is green" half of the contract:
    # a branch whose tests were committed first and are still red has not finished s4.
    # "The other gates" are the ones s4 can make green — the guard- and test-phase gates
    # (#1165): a pre-merge gate needs the pull request and says nothing about the tests
    # the branch was written against, and it would otherwise turn the order gate red on
    # every loop iteration of a project that carries one. `revert-check` reads the same
    # verdict: a revert against a red suite cannot tell which failures it caused.
    phase_of = {spec.id: spec.phase for spec in now}
    judged = [o for o in outcomes if phase_of.get(o.gate) in loop.JUDGED_PHASES]
    if empty is not None:
        # No gate in any phase is red in every phase, the order gate's input included.
        # `phase_of` has no entry for it — it is not a planned spec — so without this a
        # test-first history beside `FAIL gates` certified `tdd-order` green (#1368 review).
        judged.append(empty)
    green = not fnd.summarize(gates.collect_findings(judged)).blocked
    head_kw = {"head_ref": head_ref} if head_ref != "HEAD" else {}
    result = None
    for spec in later:
        # The deferred gates are evaluated here rather than through the runner, so the
        # runner's phase scope does not reach them. Apply the same test: a scope that
        # excludes a gate's phase must report it `not_run`, like any other gate outside
        # the run (#1172).
        if phases is not None and spec.phase not in phases:
            outcomes.append(gates.run_gates((spec,), lambda _spec: (True, [], False, True))[0])
        elif spec.id == revertcheck.GATE_ID and empty is not None:
            # Planned alone it has no green suite to revert against; say that, not that
            # absent gates are red (#1289 review).
            verdict = revertcheck.cannot_judge(revertcheck.PLANNED_ALONE)
            outcomes.append(_revert_check_gate_outcome(spec, verdict))
        elif spec.id == revertcheck.GATE_ID:
            outcomes.append(_revert_check_outcome(spec, config, root, gates_green=green, **head_kw))
        else:
            outcome, result = _tdd_order_outcome(spec, config, root, gates_green=green, **head_kw)
            outcomes.append(outcome)
    return outcomes, result


def _revert_check_outcome(
    spec: GateSpec,
    config: cfg.ProjectConfig,
    root: str,
    *,
    gates_green: bool,
    clock: Callable[[], float] = time.monotonic,
    head_ref: str = "HEAD",
) -> GateOutcome:
    """Evaluate the opt-in ``revert-check`` gate (#1289): git and the test runs here, the
    decisions in :mod:`keel.revertcheck`.

    The diff is the range every other gate reads (:func:`_ship_base_ref`). The reverts run
    in a **scratch worktree** of the committed ``HEAD`` under the OS temp directory — the
    operator's checkout is never touched — which is removed when the check ends, whatever
    happened in it. Each run starts from a clean tree (:func:`keel.git.reset_clean`), so
    neither a previous revert nor its bytecode can answer for the next one.
    """
    settings = revertcheck.resolve(
        config.knobs.revert_check,
        build_cmd=config.knobs.build_gate_cmd,
        gate_timeout_s=config.knobs.gate_timeout_s,
    )
    verdict = _revert_check_verdict(
        settings, config, root, gates_green=gates_green, clock=clock, head_ref=head_ref
    )
    return _revert_check_gate_outcome(spec, verdict)


def _revert_check_gate_outcome(spec: GateSpec, verdict: revertcheck.Verdict) -> GateOutcome:
    return GateOutcome(
        spec.id,
        verdict.ok,
        verdict.findings,
        skipped=verdict.skipped,
        on_fail=spec.on_fail,
        unconfigured=verdict.unconfigured,
    )


def _revert_check_verdict(
    settings: revertcheck.Settings,
    config: cfg.ProjectConfig,
    root: str,
    *,
    gates_green: bool,
    clock: Callable[[], float],
    head_ref: str = "HEAD",
) -> revertcheck.Verdict:
    tests = revertcheck.test_paths(config.policy_pack)
    early = revertcheck.precheck(settings, tests=tests, gates_green=gates_green)
    if early is not None:
        return early
    base_ref = _ship_base_ref(config.base_branch, root)
    diff_text = git.revert_diff(base_ref, head_ref, cwd=root)
    head = git.rev_parse(head_ref, cwd=root)
    if diff_text is None or head is None:
        return revertcheck.cannot_judge(
            f"could not read the diff between {base_ref} and {head_ref}"
        )
    files = revertcheck.parse_diff(diff_text)
    widened = revertcheck.context_problem(files)
    if widened is not None:
        return revertcheck.cannot_judge(widened)
    plan = revertcheck.plan_changes(files, tests=tests, paths=settings.paths, unit=settings.unit)
    if not plan.changes:
        return revertcheck.judge(plan, None)
    with tempfile.TemporaryDirectory(prefix="keel-revert-check-", ignore_cleanup_errors=True) as d:
        scratch, hooks = os.path.join(d, "worktree"), os.path.join(d, "hooks")
        os.mkdir(hooks)
        added = git.worktree_add_detached(scratch, head, hooks_path=hooks, cwd=root)
        if not added.ok:
            why = (added.output.strip().splitlines() or ["git worktree add failed"])[-1]
            return revertcheck.cannot_judge(f"could not create a scratch worktree: {why}")
        try:
            report = revertcheck.execute(
                plan.changes,
                settings,
                revert=_reverter(scratch, os.path.join(d, "change.patch")),
                test=_revert_tester(scratch, settings.cmd),
                clock=clock,
            )
        finally:
            git.worktree_remove(scratch, cwd=root)
    return revertcheck.judge(plan, report)


def _reverter(scratch: str, patch_path: str) -> revertcheck.Reverter:
    """The I/O half of one revert: clean the scratch tree, then undo the change in it.

    The patch is written back **byte for byte**: git's output was decoded as UTF-8 with
    ``surrogateescape`` (:func:`keel.runner.run_argv`), so a Latin-1 or otherwise non-UTF-8
    source line holds surrogates, and encoding them the same way restores its bytes. A
    strict encode raised ``UnicodeEncodeError`` before ``git apply`` ever ran.
    """

    def revert(change: revertcheck.Change) -> revertcheck.Reverted:
        if not git.reset_clean(cwd=scratch):
            return revertcheck.Reverted(applied=False)
        Path(patch_path).write_text(
            change.patch, encoding="utf-8", errors="surrogateescape", newline="\n"
        )
        return revertcheck.Reverted(git.apply_reverse(patch_path, cwd=scratch).ok)

    return revert


def _revert_tester(scratch: str, cmd: str | None) -> revertcheck.Tester:
    """Run the test command in the scratch tree as it stands.

    Without git's repository variables (:func:`keel.git.scratch_env`): a suite that runs git
    must reach the scratch tree, not the repository an inherited ``GIT_DIR`` names.
    """

    def test(timeout: int) -> revertcheck.RunResult:
        result = run_command(cmd or "", cwd=scratch, timeout=timeout, env=git.scratch_env())
        return revertcheck.RunResult(result.ok, result.timed_out, result.output)

    return test


def _cmd_version(args: argparse.Namespace) -> int:
    print(f"keel {__version__}")
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    rc = 0
    for path in args.paths:
        try:
            config = cfg.load_config(path)
        except FileNotFoundError:
            print(f"MISSING  {path}")
            rc = 1
            continue
        except cfg.ConfigError as exc:
            print(f"INVALID  {path}")
            print(f"         {exc}".replace("\n", "\n         "))
            rc = 1
            continue

        if args.root is not None:
            try:
                load_extensions(config, args.root, strict=True)
            except ExtensionError as exc:
                print(f"INVALID  {path} (extensions)")
                print(f"         {exc}".replace("\n", "\n         "))
                rc = 1
                continue
        print(f"OK       {path}  ({config.repo or '-'}, base {config.base_branch})")
    return rc


def _autostamp(
    config: cfg.ProjectConfig,
    root: str,
    command: str,
    run_id: str | None,
    phase: str,
    *,
    status: str = "running",
    verdict: str | None = None,
    issue: int | None = None,
    pr: int | None = None,
) -> None:
    """Record a run on keel-visual's board at ``phase`` from a deterministic core call.

    The agent orchestrates the backbone but reliably **skips** the per-phase
    ``keel activity`` calls, so runs (real ``keel ship`` included) went invisible.
    Instead, the commands the backbone *always* runs do the stamping: ``keel plan``
    (Step 0 → first phase), ``keel run-gates`` (s8 test), and ``keel merge`` (s10,
    stamped ``merged`` — a real merge landed, distinct from a soft ``done``).
    A run therefore shows up **and advances** — start → test → merged — independent of
    agent discipline. Opt-in via ``--run-id``. Fail-soft: no run-id / unknown command /
    unknown phase / write error / pre-activity core is a no-op, never an aborted command.
    Never moves a run backward (a re-run of an earlier step won't undo later progress);
    ``merged`` is terminal and is never overwritten by a later stamp.

    ``verdict`` records whether the phase was *passed*. The never-regress rule is about
    position, so it stays keyed on phase alone — but position was all that was recorded,
    which is why a red gate looked exactly like an in-progress one (#636).
    """
    if not run_id or not flows.is_known(command):
        return
    order = [p.id for p in flows.flow_for(command)]
    if phase not in order:
        return
    try:
        path = activity.record_path(root, config, run_id)
        # Held or not, the stamp lands: the lock only keeps a delegate's concurrent count
        # (#1373) from being overwritten by this rebuild.
        with activity.record_lock(_lock_root(root), path, owner=f"stamp-{phase}"):
            existing = activity.read_activity(path)
            if existing and existing.get("status") == "merged":
                return  # merged is terminal; never overwrite a landed run
            if (
                status == "running"
                and existing
                and existing.get("status") == "running"
                and existing.get("phase") in order
                and order.index(existing["phase"]) > order.index(phase)
            ):
                return  # don't regress a more-advanced still-running run
            record = activity.build_activity_record(
                command=command,
                run_id=run_id,
                phase=phase,
                status=status,
                verdict=verdict,
                issue=issue,
                pr=pr,
            )
            record = activity.carry_identity(record, existing)
            activity.write_activity(path, activity.carry_usage(record, existing))
    except (activity.ActivityError, OSError):
        return


def _plan_stamp_activity(args: argparse.Namespace, config: cfg.ProjectConfig) -> None:
    """Stamp the run from the Step 0 ``keel plan`` call (first phase). See :func:`_autostamp`."""
    command = args.command_contract
    if not flows.is_known(command):
        return
    _autostamp(
        config,
        args.root,
        command,
        getattr(args, "run_id", None),
        flows.flow_for(command)[0].id,
        issue=getattr(args, "issue", None),
        pr=getattr(args, "pull_request", None),
    )


def _cmd_plan(args: argparse.Namespace) -> int:
    try:
        config = cfg.load_config(args.path)
    except FileNotFoundError:
        print(f"no such config: {args.path}", file=sys.stderr)
        return 1
    except cfg.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        ledger.resolve_path(args.root, config)
        checkpoint.resolve_path(args.root, config)
    except ledger.LedgerError as exc:
        print(f"invalid ledger path: {exc}", file=sys.stderr)
        return 1
    except checkpoint.CheckpointError as exc:
        print(f"invalid checkpoint path: {exc}", file=sys.stderr)
        return 1

    loaded, problems = load_extensions(config, args.root, strict=False)
    mode = tdd.resolve_mode(config.knobs.implement_mode, flag=args.tdd)
    try:
        plan = orch.build_plan(config, loaded, implement_mode=mode.name)
    except gates.GateError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    requirement = (
        runtime.scan_capability_requirement(args.command_contract, config)
        if args.command_contract in {"regression", "review-all-day"}
        else _capability_requirement(args.command_contract, config, loaded)
    )
    report = runtime.detect(args.root)
    evaluation = runtime.evaluate(requirement, report)
    transport = github_transport.resolve(report)
    try:
        approved_scopes, approval_source, approval_operator, consent_mode = _approved_consent(
            args,
            config,
            _has_live_consent_scope(args, args.command_contract, config, requirement, loaded),
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    contract = contracts.build_command_contract(
        command=args.command_contract,
        profile=args.profile,
        config=config,
        loaded=loaded,
        plan=plan,
        requirement=requirement,
        evaluation=evaluation,
        transport=transport,
        extension_problems=tuple(problems),
        dry_run=not args.live,
        approved_consent_scopes=approved_scopes,
        consent_approval_source=approval_source,
        consent_mode=consent_mode,
        operator=approval_operator,
        target=args.target,
        reviewer_override=args.reviewers,
        review_tier=args.review_tier,
        review_comments=args.review_comments,
        jury=args.jury,
        no_jury=args.no_jury,
        jury_advisory=args.jury_advisory,
        issue_title=args.issue_title,
        issue_body=args.issue_body,
        # Retrieved here as well as in `_cmd_ship`: s4 composes the implement
        # brief from what `keel plan` printed, long before s5 runs `keel ship`,
        # so the brief this feature exists for saw nothing when only ship had it.
        learnings=_retrieve_learnings(args, config, None),
        issue_labels=_issue_labels(args),
        role=args.role,
        delegate=args.delegate,
        review_delegates=tuple(args.review_delegate),
        tdd_override=args.tdd,
        loop_override=getattr(args, "loop", False),
        loop_budget=getattr(args, "max_iterations", None),
        # The panel-availability probe for the tier this contract is being built at
        # (#1066) — the same measurement `_review_assignment` hands the other six
        # surfaces, so `keel plan` cannot publish a panel the run it plans could not
        # staff.
        jury_availability=providerprobe.jury_availability(
            config, tier=args.review_tier, profile=args.team_profile
        ),
        # `plan` accepts these, so `plan` has to resolve them. Accepting a flag and then
        # not threading it published an assignment that disagreed with the one `ship`
        # renders from the identical command line — two answers to the one question this
        # resolver exists to answer once (#1014).
        effort=args.effort,
        team_profile=args.team_profile,
    )
    consent_ok, consent_message = consent.assert_operator_consent(contract["operator_consent"])
    if args.json:
        print(
            json.dumps(
                {
                    "contract": contract,
                    "plan": orch.plan_as_dict(plan),
                    "capabilities": evaluation.as_dict(),
                    "github_transport": transport.as_dict(),
                },
                indent=2,
                sort_keys=True,
            )
        )
    else:
        print(orch.render_plan(config, plan))
        print(evaluation.render())
        print(f"operator consent: {contract['operator_consent']['status']}")
        print(f"  {contract['operator_consent']['consent_prompt']}")
    for prob in problems:
        print(f"  ! extension not loaded: {prob}", file=sys.stderr)
    if not consent_ok:
        print(consent_message, file=sys.stderr)
        return 1
    _plan_stamp_activity(args, config)  # surface the run on the board from Step 0
    return 0


def _cmd_run_gates(args: argparse.Namespace) -> int:
    try:
        config = cfg.load_config(args.path)
    except FileNotFoundError:
        print(f"no such config: {args.path}", file=sys.stderr)
        return 1
    except cfg.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    config = _effective_base_config(config, getattr(args, "pull_request", None), args.root)

    loaded, problems = load_extensions(config, args.root, strict=False)
    for prob in problems:
        print(f"  ! extension not loaded: {prob}", file=sys.stderr)

    mode = tdd.resolve_mode(config.knobs.implement_mode, flag=args.tdd)
    try:
        specs = gates.plan_gates(config, loaded, implement_mode=mode.name)
    except gates.GateError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    requirement = _capability_requirement("run-gates", config, loaded)
    report = runtime.detect(args.root)
    evaluation = runtime.evaluate(requirement, report)
    if not evaluation.ok:
        print(evaluation.render(), file=sys.stderr)
        return 1
    if evaluation.missing_optional:
        print(evaluation.render(), file=sys.stderr)

    # The same helper `keel ship` uses. `_gate_runner` runs the **jury** on this diff,
    # so a second spelling meant the same jury on the same branch at the same head got
    # different input depending on which command invoked it: after a base merge,
    # `main...HEAD` carries the commits that merge brought in and `origin/main...HEAD`
    # does not (#1184).
    phases = _run_gate_phases(args.phases)
    if phases is _PHASE_SCOPE_INVALID:
        print(
            f"--phases: unknown phase in {args.phases!r}; "
            f"choose from {', '.join(gates.BACKBONE_PHASES)}",
            file=sys.stderr,
        )
        return 2

    base_ref = _ship_base_ref(config.base_branch, args.root)
    diff_text = git.diff(base_ref, "HEAD", cwd=args.root)
    outcomes, _tdd_result = _run_planned_gates(
        specs,
        _gate_runner(
            args.root,
            diff_text,
            jury_mode="gating",
            timeout=config.knobs.gate_timeout_s,
            run_jury=not args.defer_jury,
            phases=phases,
        ),
        config=config,
        root=args.root,
        phases=phases,
    )
    verdict = fnd.summarize(gates.collect_findings(outcomes))
    # Stamp *after* the verdict exists, and carry it. Stamping on reach alone recorded
    # a red gate as `phase: s8, status: running` with no failure signal, so the board
    # painted a run that failed its gates as one still working through them (#636).
    _autostamp(
        config,
        args.root,
        args.gate_command,
        getattr(args, "run_id", None),
        args.gate_phase,
        verdict="blocked" if verdict.blocked else "pass",
        issue=getattr(args, "issue", None),
        pr=getattr(args, "pull_request", None),
    )  # the run reached the test gate (s8)
    if args.json:
        # The machine report the s4 loop reads (#1165): the plan beside the outcomes, so
        # `keel loop brief` can tell a command gate from an agentic or pre-merge one.
        report = {
            "schema_version": "keel.run-gates.v1",
            "phase": args.gate_phase,
            "jury_run": not args.defer_jury,
            "gates": [contracts.gate_as_dict(spec) for spec in specs],
            "gate_outcomes": [contracts.gate_outcome_as_dict(o) for o in outcomes],
            "blocked": verdict.blocked,
        }
        print(json.dumps(report, indent=2, sort_keys=True))
        return 1 if verdict.blocked else 0
    for o in outcomes:
        # A timeout still blocks; it is labelled apart so a slow host does not read
        # as a broken test (and a hanging command still reads as red).
        status = _gate_status(o)
        print(f"  {status:>7}  {o.gate}")

    for f in verdict.findings:
        # The headline stays one scannable line; the rest of the message is
        # printed beneath it rather than discarded (#973). `runner._tail`
        # deliberately collects the last 20 lines of a failing command, and
        # `.splitlines()[0]` used to drop nineteen of them at the last step —
        # so a failing `make test` reported a stray ResourceWarning instead of
        # the FAIL line, and #972 could not be diagnosed from its own CI log.
        headline, *detail = f.message.splitlines()
        print(f"    [{f.severity}] {f.source}: {headline}")
        for line in detail:
            print(f"      {line}")
    if verdict.blocked:
        print("BLOCKED — merge is gated by the findings above")
        return 1
    return 0


def _cmd_window(args: argparse.Namespace) -> int:
    try:
        config = cfg.load_config(args.path)
    except FileNotFoundError:
        print(f"no such config: {args.path}", file=sys.stderr)
        return 1
    except cfg.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    if not config.timezone or not config.merge_window:
        print("no merge window configured (needs timezone + merge_window)")
        return 0
    is_open = window.is_merge_open(config.timezone, config.merge_window)
    state = "OPEN" if is_open else "CLOSED (night no-merge)"
    print(f"merge window {state}  [{config.timezone} {config.merge_window}]")
    return 0


def _cmd_claim(args: argparse.Namespace) -> int:
    result = lock.claim_resource(_lock_root(args.root), args.resource, owner=args.owner)
    if args.json:
        print(json.dumps(result.as_dict(), indent=2, sort_keys=True))
    else:
        print(f"keel claim — {result.status}  {result.resource}")
        print(f"  owner : {result.owner}")
        print(f"  path  : {result.path}")
        if result.holder:
            print(f"  holder: {result.holder}")
    return 0 if result.granted else 1


def _cmd_release(args: argparse.Namespace) -> int:
    result = lock.release_resource(_lock_root(args.root), args.resource, owner=args.owner)
    if args.json:
        print(json.dumps(result.as_dict(), indent=2, sort_keys=True))
    else:
        print(f"keel release — {result.status}  {result.resource}")
        print(f"  owner : {result.owner}")
        print(f"  path  : {result.path}")
        if result.holder:
            print(f"  holder: {result.holder}")
    return 0 if result.status in {"released", "missing"} else 1


def _cmd_worktree_remove(args: argparse.Namespace) -> int:
    try:
        worktree_path = _validated_worktree_path(args.root, args.worktree)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    result = git.worktree_remove(str(worktree_path), cwd=args.root)
    if args.json:
        print(
            json.dumps(
                {
                    "worktree": str(worktree_path),
                    "removed": result.ok,
                    "code": result.code,
                    "output": result.output,
                },
                indent=2,
                sort_keys=True,
            )
        )
    else:
        print(f"keel worktree-remove — {'removed' if result.ok else 'failed'}  {worktree_path}")
        if result.output.strip():
            print(result.output.strip())
    return 0 if result.ok else 1


def _parse_labels(raw: str | None) -> tuple[str, ...]:
    """Split a comma-separated ``--issue-labels`` value into clean labels."""
    if not raw:
        return ()
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _gather_issue_facts(args: argparse.Namespace) -> tuple[str, tuple[str, ...], bool]:
    """Resolve the issue title + labels for blocker evaluation.

    Offline path: take ``--issue-title`` / ``--issue-labels`` verbatim. Live
    path: when ``--issue`` is given, fetch the authoritative title/labels from
    the host via ``gh`` (fail-soft — a failed fetch falls back to the args).

    Returns ``(title, labels, authoritative)``. ``authoritative`` is True ONLY
    when ``--issue N`` was given AND the live ``gh`` fetch succeeded and parsed
    into a real dict carrying the host's title/labels. When ``--issue`` is
    absent, or the fetch failed / fell back to the agent-supplied args, it is
    False — the facts are agent-supplied and must not self-justify a window
    bypass (audit GAP-11).
    """
    title = args.issue_title or ""
    labels = _parse_labels(args.issue_labels)
    authoritative = False
    issue = getattr(args, "issue", None)
    if issue is not None:
        result = github.issue_facts(issue, cwd=args.root)
        if result.ok:
            try:
                data = json.loads(result.stdout)
            except json.JSONDecodeError:
                data = None
            if isinstance(data, dict):
                authoritative = True
                if isinstance(data.get("title"), str):
                    title = data["title"]
                raw_labels = data.get("labels")
                if isinstance(raw_labels, list):
                    labels = tuple(
                        str(item.get("name"))
                        for item in raw_labels
                        if isinstance(item, dict) and isinstance(item.get("name"), str)
                    )
    return title, labels, authoritative


def _cmd_guard(args: argparse.Namespace) -> int:
    try:
        config = cfg.load_config(args.path)
    except FileNotFoundError:
        print(f"no such config: {args.path}", file=sys.stderr)
        return 1
    except cfg.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        rules = guard.resolve_rules(config)
    except guard.GuardError as exc:
        print(f"invalid blocker rules: {exc}", file=sys.stderr)
        return 1

    title, labels, _authoritative = _gather_issue_facts(args)
    result = guard.evaluate(title, labels, rules=rules)
    if args.json:
        print(json.dumps(result.as_dict(), indent=2, sort_keys=True))
    else:
        verdict = "BLOCKER" if result.is_blocker else "not a blocker"
        print(f"keel guard — {verdict}")
        print(f"  title  : {title}")
        print(f"  labels : {', '.join(labels) or '(none)'}")
        if result.matched:
            print(f"  matched: {', '.join(result.matched)}")
        else:
            print("  matched: (none)")
    return 0


def _hotfix_justification(
    args: argparse.Namespace, config: cfg.ProjectConfig, operator: str | None
) -> tuple[dict[str, object] | None, str | None]:
    """Resolve the justification required for a ``--hotfix`` window bypass.

    Returns ``(justification, None)`` on success or ``(None, error)`` when the
    hotfix is refused. A hotfix must carry one of two justifications, recorded
    in the ledger:

    * ``matched-rule`` — ``--blocker-rule <id>`` names a rule that actually fires
      for this issue under :mod:`keel.guard`; or
    * ``operator-override`` — an explicit ``--operator-override`` paired with a
      named ``--operator`` (the audited human override).

    With neither, the bypass is refused (closing audit GAP-11: an agent can no
    longer flip ``--hotfix`` on the flag alone).

    The ``matched-rule`` path requires **host-authoritative** issue facts: it
    refuses unless ``--issue N`` was given and the live ``gh`` fetch succeeded,
    so an agent cannot self-justify a window bypass with a fabricated
    ``--issue-title``. The ``operator-override`` path (the audited human escape)
    is unaffected.
    """
    if args.blocker_rule:
        try:
            rules = guard.resolve_rules(config)
        except guard.GuardError as exc:
            return None, f"invalid blocker rules: {exc}"
        title, labels, authoritative = _gather_issue_facts(args)
        if not authoritative:
            return None, (
                "hotfix matched-rule justification requires --issue <N> "
                "(host-authoritative title/labels); agent-supplied --issue-title "
                "is not accepted for a window bypass — use --operator-override instead"
            )
        result = guard.evaluate(title, labels, rules=rules)
        if args.blocker_rule not in result.rule_ids:
            return None, f"unknown blocker rule {args.blocker_rule!r}"
        if args.blocker_rule not in result.matched:
            return None, (
                f"blocker rule {args.blocker_rule!r} did not match the issue "
                "(title/labels do not satisfy the rule)"
            )
        return {
            "kind": "matched-rule",
            "rule_id": args.blocker_rule,
            "matched": list(result.matched),
        }, None
    if args.operator_override:
        if not operator:
            return None, "--operator-override requires a named --operator for the audit trail"
        return {"kind": "operator-override", "operator": operator}, None
    return None, (
        "hotfix requires a justification: pass --blocker-rule <id> matching a "
        "keel guard rule for the issue, or --operator-override with a named --operator"
    )


CHECKPOINT_MERGE_STEP = "s10"

#: ``--capture-status`` value for a live run that never reached s11, so it has no
#: capture outcome to report. Deliberately **not** a member of
#: :data:`keel.capture.STATUSES`: those are outcomes of a capture that happened,
#: and adding a fourth would make :func:`keel.capture.parse_marker` accept a
#: marker that asserts a capture nobody performed.
#:
#: Without it, ``--live --append-ledger`` forced every run to claim one of the
#: three real outcomes, which broke two things (#945):
#:
#: * a **rebased PR could never be merged again**. The gates record is keyed on
#:   ``(pr, head_sha)`` so a new head needs a new record, and
#:   :func:`keel.ledger.existing_capture_marker` refused a second record carrying
#:   a marker for the same PR *whatever its head* — and every accepted status
#:   produced one. Both guards were right; the record had no way to satisfy one
#:   without violating the other. #1157 keys the clash on ``(pr, head_sha)`` too,
#:   so that particular deadlock is gone and this flag is no longer the only way
#:   out of it. The reason below is the one that remains, and it is enough.
#: * a record **asserted a capture that never happened**. A real status is read
#:   back as a capture outcome — including by
#:   :func:`keel.ledger._is_merged_ship_run`, which treats one as evidence the PR
#:   merged — so a run that died at s10 had to lie about reaching s11.
#:
#: Resolving to ``None`` fixes both: the record is built with ``marker: None``
#: (:func:`keel.capture.record_marker` already handles this), which no
#: ``existing_capture_marker`` clash can match and no capture reader mistakes for
#: an outcome. The flag itself stays **required**, so the operator still states
#: explicitly that this run did not capture rather than silently omitting it.
#:
#: The record also carries ``capture.not_run: True``, which
#: :func:`keel.ledger._is_merged_ship_run` reads as settling the question before
#: the assessment is consulted. Without it the assessment branch — which treats a
#: recommendation to merge as proof the PR merged — counted a rebase re-record as
#: a merged PR whose marker had gone missing, reporting a capture gap that is not
#: there. Only the explicit declaration does this; a bare ``status: None`` still
#: falls through, so a marker that genuinely went missing is still reported.
CAPTURE_STATUS_NOT_RUN = "not-run"


def _checkpoint_gate(
    args: argparse.Namespace,
    config: cfg.ProjectConfig,
    *,
    run_id: str | None,
    operator: str | None,
    head_sha: str | None = None,
) -> tuple[dict[str, object], str | None]:
    """Gate the merge on a covering checkpoint for the run at step s10.

    Returns ``(payload, None)`` when the merge may proceed or ``(payload, error)``
    when it must be refused. The gate is enforced only when checkpointing is
    *configured* for the project (``policy_pack.reports.checkpoint``); when it is
    absent the gate degrades to advisory (back-compat — flows that never wrote a
    checkpoint still merge). The ``--no-checkpoint-gate`` escape requires a named
    ``--operator`` (mirroring ``--operator-override``) and records the bypass in
    the merge payload audit trail.

    This is the thin I/O layer: it reads the checkpoint file and delegates the
    decision to :func:`keel.checkpoint.covering_checkpoint` (pure).
    """
    _, path_source = checkpoint.configured_checkpoint_path(config)
    configured = path_source == "policy_pack.reports.checkpoint"

    if args.no_checkpoint_gate:
        if not operator:
            return (
                {
                    "enforced": configured,
                    "status": "bypass-refused",
                    "bypassed": False,
                    "reason": "--no-checkpoint-gate requires a named --operator",
                },
                "--no-checkpoint-gate requires a named --operator for the audit trail",
            )
        return (
            {
                "enforced": configured,
                "status": "bypassed",
                "bypassed": True,
                "operator": operator,
                "expected_step": CHECKPOINT_MERGE_STEP,
                "reason": "checkpoint gate bypassed by operator",
            },
            None,
        )

    if not configured:
        return (
            {
                "enforced": False,
                "status": "advisory-skip",
                "bypassed": False,
                "reason": "no checkpoint configured (policy_pack.reports.checkpoint); advisory",
            },
            None,
        )

    if not run_id:
        bypass = (
            f"--no-checkpoint-gate --operator {shlex.quote(operator)}"
            if operator
            else "--no-checkpoint-gate --operator <operator>"
        )
        return (
            {
                "enforced": True,
                "status": "missing",
                "bypassed": False,
                "expected_step": CHECKPOINT_MERGE_STEP,
                "reason": (
                    "checkpointing is configured but no run-id is available "
                    "(pass --run-id or record a gates-pass for this head)"
                ),
            },
            (
                "checkpointing is configured but no run-id is available for the "
                f"checkpoint gate; pass --run-id <run-id> or bypass with {bypass}"
            ),
        )

    try:
        path = checkpoint.resolve_path(args.root, config)
        record = checkpoint.read_checkpoint(path)
    except checkpoint.CheckpointError as exc:
        return (
            {"enforced": True, "status": "invalid", "bypassed": False, "reason": str(exc)},
            f"invalid checkpoint: {exc}",
        )
    coverage = checkpoint.covering_checkpoint(
        record,
        run_id,
        CHECKPOINT_MERGE_STEP,
        path=args.path,
        root=args.root,
        pull_request=args.pr,
        head_sha=head_sha,
    )
    gate_payload = {
        "enforced": True,
        "status": coverage["status"],
        "bypassed": False,
        "expected_step": CHECKPOINT_MERGE_STEP,
        "run_id": run_id,
        "checkpoint_step": coverage["checkpoint_step"],
        "reason": coverage["reason"],
    }
    if coverage["covered"]:
        return gate_payload, None
    return gate_payload, coverage["reason"]


def _record_merge_in_checkpoint(
    args: argparse.Namespace, config: cfg.ProjectConfig, run_id: str | None
) -> dict[str, object]:
    """Write the landed merge into the run's checkpoint (#1448). Fail-soft.

    The thin I/O around :func:`keel.checkpoint.mark_merged`. The merge has already landed, so
    nothing here may turn it into a failure: an unreadable or unwritable checkpoint is
    reported in the payload and the merge still reports ``merged``.
    """
    if not run_id:
        return {"updated": False, "reason": "no run-id"}
    try:
        path = checkpoint.resolve_path(args.root, config)
        merged = checkpoint.mark_merged(checkpoint.read_checkpoint(path), run_id)
        if merged is None:
            return {"updated": False, "reason": f"no checkpoint for run {run_id}"}
        checkpoint.write_checkpoint(path, merged)
    # ValueError covers CheckpointError and a checkpoint that is not UTF-8 (UnicodeDecodeError).
    except (OSError, ValueError) as exc:
        return {"updated": False, "reason": f"checkpoint not updated: {exc}"}
    return {
        "updated": True,
        "run_id": run_id,
        "current_step": merged["position"]["current_step"],
    }


def _cmd_merge(args: argparse.Namespace) -> int:
    args.live = True
    try:
        config = cfg.load_config(args.path)
    except FileNotFoundError:
        print(f"no such config: {args.path}", file=sys.stderr)
        return 1
    except cfg.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    config = _effective_base_config(config, args.pr, args.root)

    loaded, problems = load_extensions(config, args.root, strict=False)
    for prob in problems:
        print(f"  ! extension not loaded: {prob}", file=sys.stderr)
    requirement = runtime.CapabilityRequirement(required=("git",), optional=("gh", "gh-auth"))
    report = runtime.detect(args.root)
    evaluation = runtime.evaluate(requirement, report)
    transport = github_transport.resolve(report)
    if not evaluation.ok or not transport.supports("pr_merge"):
        print(evaluation.render(), file=sys.stderr)
        print(transport.render(), file=sys.stderr)
        return 1
    try:
        approved_scopes, approval_source, approval_operator, consent_mode = _approved_consent(
            args, config, True
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    operator_consent = consent.build_consent_contract(
        command="merge",
        side_effects=("git_worktree", "merge"),
        dry_run=False,
        approved_scopes=approved_scopes,
        approval_source=approval_source,
        mode=consent_mode,
        operator=approval_operator,
        target=f"PR #{args.pr}",
    )
    consent_ok, consent_message = consent.assert_operator_consent(operator_consent)
    if not consent_ok:
        print(consent_message, file=sys.stderr)
        return 1
    escalation = consent.evaluate_escalation(
        risk_tier=args.risk_tier,
        trust_signal=args.trust_signal,
        side_effects=("git_worktree", "merge", *args.escalation_side_effect),
        retry_count=args.retry_count,
        conflicting_sources=args.conflicting_sources,
        changed_lines=args.changed_lines,
    )
    missing_escalation_scope = [
        scope for scope in escalation["consent_scope"] if scope not in approved_scopes
    ]
    if escalation["operator_required"] and missing_escalation_scope:
        payload = {
            "schema_version": "keel.merge.v1",
            "pull_request": args.pr,
            "status": "fail",
            "reason": "operator escalation required",
            "escalation": escalation,
            "missing_scope": missing_escalation_scope,
        }
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(
                "operator escalation required: missing approved scope "
                f"{', '.join(missing_escalation_scope)}",
                file=sys.stderr,
            )
        return 1

    hotfix_justification: dict[str, object] | None = None
    if args.hotfix:
        hotfix_justification, hotfix_error = _hotfix_justification(args, config, approval_operator)
        if hotfix_justification is None:
            payload = {
                "schema_version": "keel.merge.v1",
                "pull_request": args.pr,
                "status": "fail",
                "reason": "hotfix justification required",
                "hotfix_justification": None,
            }
            if args.json:
                print(json.dumps(payload, indent=2, sort_keys=True))
            else:
                print(hotfix_error, file=sys.stderr)
            return 1

    owner = args.owner or f"keel-merge-pr-{args.pr}"
    claim = lock.claim_resource(_lock_root(args.root), "merge", owner=owner)
    payload: dict[str, object] = {
        "schema_version": "keel.merge.v1",
        "pull_request": args.pr,
        "lock": claim.as_dict(),
        "window": None,
        "ci": None,
        "evidence": None,
        "gates_sha": None,
        "escalation": escalation,
        "hotfix_justification": hotfix_justification,
        "checkpoint_gate": None,
        "merged": False,
    }
    if not claim.granted:
        return _finish_merge(args, payload, "resource lock is already held", code=1)
    try:
        if not args.hotfix and config.timezone and config.merge_window:
            open_now = window.is_merge_open(config.timezone, config.merge_window)
            payload["window"] = {
                "open": open_now,
                "timezone": config.timezone,
                "merge_window": config.merge_window,
            }
            if not open_now:
                return _finish_merge(args, payload, "merge window is closed", code=1)
        elif args.hotfix:
            payload["window"] = {"bypassed": True, "reason": "hotfix"}

        try:
            transport, snapshot = _merge_snapshot_over_best_transport(args)
        except _SnapshotFailed as exc:
            payload["transport"] = exc.transport
            return _finish_merge(args, payload, str(exc), code=1)
        payload["transport"] = transport
        payload["ci"] = snapshot["ci"]
        if snapshot["merge_state"] not in {"CLEAN", "HAS_HOOKS", "UNKNOWN"}:
            reason_code, reason_text = _merge_state_reason(
                str(snapshot["merge_state"]), snapshot["ci"], config.base_branch, args.pr
            )
            payload["reason_code"] = reason_code
            return _finish_merge(args, payload, reason_text, code=1)
        ci_state = snapshot["ci"]["state"]
        if ci_state not in ("pass", "no-checks"):
            return _finish_merge(args, payload, f"CI is {ci_state}", code=1)

        evidence_payload = _verify_merge_evidence(args, config, phase=evidence.PHASE_PRE_MERGE)
        payload["evidence"] = evidence_payload
        # **One head, or no merge.** The snapshot and the evidence load each read the pull
        # request's head, and what follows is judged across the two reads: the CI rollup and
        # the merge pin come from the first; the verdicts, the changed files and the heads a
        # capture landing covers come from the second. A push between them had the covered
        # set of one head admit the gates-pass lookup for another — and that other head was
        # the one merged. Both reads must name the same commit, and it must be a commit.
        snapshot_head = snapshot["head_sha"]
        if not snapshot_head or evidence_payload.get("head_sha") != snapshot_head:
            return _finish_merge(
                args,
                payload,
                "the pull request's head changed while it was being checked "
                f"({snapshot_head or 'unreadable'}, then "
                f"{evidence_payload.get('head_sha') or 'unreadable'}); run keel merge again",
                code=1,
            )
        if ci_state == "no-checks":
            # ship.md's rule, now enforced in core rather than by adapter prose: an
            # empty check set is acceptable only when every changed path is a docs
            # path. Checked after the evidence load because that is what supplies the
            # changed-file list, and only on this branch so a red CI still short-
            # circuits before any extra API work.
            docs_only = evidence_payload.get("docs_only") is True
            payload["ci_no_checks_docs_only"] = docs_only
            if not docs_only:
                return _finish_merge(
                    args, payload, "CI did not run on a non-docs PR (empty check set)", code=1
                )
        if not evidence_payload["enforced"]:
            return _finish_merge(args, payload, "evidence gate is not enforced", code=1)
        if evidence_payload["verification"]["status"] != "pass":
            # Every missing item *and* every blocking finding: a finding alone (an
            # attribution label) used to leave `missing evidence: ` naming nothing (#1420).
            reason = evidence.refusal_reason(evidence_payload["verification"])
            return _finish_merge(args, payload, reason, code=1)

        # A string from here on: the evidence load types its head, and the two are equal.
        head_sha: str = evidence_payload["head_sha"]
        gates_run_id: str | None = None
        if args.hotfix:
            payload["gates_sha"] = {"bypassed": True, "reason": "hotfix", "head_sha": head_sha}
        else:
            try:
                gates_records = ledger.read_records(
                    ledger.resolve_path(args.root, config), warn=_ledger_warning
                )
            except ledger.LedgerError as exc:
                return _finish_merge(args, payload, f"invalid run ledger: {exc}", code=1)
            matched, record = ledger.gates_pass_for_head(
                gates_records,
                args.pr,
                head_sha,
                # The same set the evidence gate just proved, not a second walk: two reads
                # of one history could disagree, and the merge would then be judged by the
                # more permissive of them. Walked from this very head, which the check
                # above is what guarantees.
                covered_heads=tuple(evidence_payload.get("covered_heads") or ()),
            )
            gates_run_id = record.get("run_id") if record else None
            payload["gates_sha"] = {
                "bypassed": False,
                "head_sha": head_sha,
                "matched": matched,
                "run_id": gates_run_id,
            }
            if not matched:
                return _finish_merge(
                    args,
                    payload,
                    f"no gates-pass recorded for the current head {head_sha}",
                    code=1,
                )

        gate_payload, gate_error = _checkpoint_gate(
            args,
            config,
            run_id=args.run_id or gates_run_id,
            operator=approval_operator,
            head_sha=head_sha,
        )
        payload["checkpoint_gate"] = gate_payload
        if gate_error is not None:
            return _finish_merge(args, payload, gate_error, code=1)

        followup, followup_error = _comment_consensus_followup(
            args,
            config,
            evidence_payload["verification"],
            head_sha,
            covered_heads=tuple(evidence_payload.get("covered_heads") or ()),
        )
        if followup is not None:
            payload["comment_consensus_followup"] = followup
        if followup_error is not None:
            return _finish_merge(args, payload, followup_error, code=1)

        if args.dry_run:
            return _finish_merge(args, payload, "dry-run: merge not performed", code=0)
        # Pinned on both wires: every check above was of this head, so GitHub is asked to
        # merge this head or nothing — `sha` over REST, `--match-head-commit` over GraphQL.
        merged = (
            github.rest_merge_pr(args.pr, method=args.method, head_sha=head_sha, cwd=args.root)
            if transport == TRANSPORT_REST
            else github.merge_pr(args.pr, method=args.method, head_sha=head_sha, cwd=args.root)
        )
        payload["merged"] = merged.ok
        payload["merge_output"] = merged.output
        if not merged.ok:
            return _finish_merge(args, payload, "gh merge failed", code=1)
        # **The landed SHA, from the call that landed it.** The merge response names the
        # commit; reading it back off the pull request is a second question whose answer
        # can still be the speculative test merge. `_merge_drift_report` already prefers
        # `--merge-sha`, so this is the same seam an operator uses.
        landed = github.rest_json(merged) if transport == TRANSPORT_REST else None
        if isinstance(landed, dict) and isinstance(landed.get("sha"), str):
            args.merge_sha = landed["sha"]
        payload["checkpoint_update"] = _record_merge_in_checkpoint(
            args, config, getattr(args, "run_id", None) or gates_run_id
        )
        _autostamp(
            config,
            args.root,
            "ship",
            getattr(args, "run_id", None) or gates_run_id,
            "s10",
            status="merged",  # real merge landed → green "merged", not soft "done"
            issue=getattr(args, "issue", None),
            pr=args.pr,
        )
        # The merge landed; now ask whether it applied only what was reviewed.
        # Documented as running after s10 since #561 and wired to nothing until
        # #934 — which is how a stale-base squash reverted #811 on main and stayed
        # there for six days. It runs here rather than in a later job because the
        # answer is most actionable in the same breath as the merge.
        verification = _merge_drift_report(args, transport=transport)
        payload["merge_verification"] = verification
        if mergeverify.is_drift(verification):
            # Distinct from 1. The merge *succeeded* — reporting failure would read
            # as "merge failed" and invite a retry of something already landed.
            # 3 says: it landed, and it may have reverted someone else's work.
            return _finish_merge(args, payload, "merged, but drift detected", code=3)
        return _finish_merge(args, payload, "merged", code=0)
    finally:
        lock.release_resource(_lock_root(args.root), "merge", owner=owner, best_effort=True)


def _comment_consensus_followup(
    args: argparse.Namespace,
    config: cfg.ProjectConfig,
    verification: dict[str, Any],
    head_sha: str,
    *,
    covered_heads: Collection[str] = (),
) -> tuple[dict[str, Any] | None, str | None]:
    """File the follow-up issue for a COMMENT panel's minors before merging (#1570).

    ``(record, error)``. ``(None, None)`` when ``team.jury.comment_consensus`` is not what
    passed the gate. Otherwise ``record`` says what was filed — or, on a dry run, what
    would be — and ``error`` is a refusal: the merge never lands past minors it could not
    track. One issue per pull request and consensus head, keyed in the run ledger
    (:data:`keel.ledger.RECORD_TYPE_JURY_FOLLOWUP`) and matched across ``covered_heads``,
    so a retried merge or an s10/s11 capture commit reuses it instead of filing another.
    """
    consensus = verification.get("comment_consensus")
    if not isinstance(consensus, dict) or not consensus.get("applied"):
        return None, None
    consensus_head = consensus.get("head")
    target_head = (
        consensus_head.strip()
        if isinstance(consensus_head, str) and consensus_head.strip()
        else head_sha
    )
    minors = [str(item) for item in consensus.get("minors") or ()]
    record: dict[str, Any] = {
        "head_sha": target_head,
        "findings": minors,
        "issue": None,
        "filed": False,
        "reused": False,
    }
    if not minors:
        return record, None
    path = ledger.resolve_path(args.root, config)
    try:
        records = ledger.read_records(
            path, warn=_ledger_warning, kinds=(ledger.RECORD_TYPE_JURY_FOLLOWUP,)
        )
    except ledger.LedgerError as exc:
        return record, f"invalid run ledger: {exc}"
    existing = ledger.jury_followup_for_head(
        records, args.pr, target_head, covered_heads=(head_sha, *covered_heads)
    )
    if existing is not None:
        record["issue"] = existing["issue"]
        record["reused"] = True
        return record, None
    if args.dry_run:
        return record, None
    refusal = "could not file the follow-up issue for the jury's minor findings"
    try:
        owner_repo = _owner_repo(config)
    except ValueError as exc:
        return record, f"{refusal}: {exc}"
    title, body = artifacts.render_jury_followup_issue(
        pr_number=args.pr, head_sha=target_head, findings=minors
    )
    result = github.create_issue(owner_repo, title, body, cwd=args.root)
    created = github.rest_json(result)
    number = created.get("number") if isinstance(created, dict) else None
    if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
        return record, f"{refusal}: {result.output.strip() or 'no issue number returned'}"
    url = created.get("html_url")
    issue = {"number": number, "url": url if isinstance(url, str) and url else None}
    record["issue"] = issue
    record["filed"] = True
    try:
        ledger.append_record(
            path,
            ledger.build_jury_followup_record(
                pr_number=args.pr,
                head_sha=target_head,
                issue_number=number,
                issue_url=issue["url"],
                findings=minors,
                recorded_at=_now_iso(),
            ),
        )
    except OSError as exc:
        return record, (
            f"filed follow-up issue #{number}, but could not record it in the run ledger "
            f"({exc}); record it before merging again, or a retry files a second issue"
        )
    return record, None


def _shipped_jury_availability(
    artifacts: dict[str, Any],
    ledger_record: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """What the *ship* measured about the panel, for a surface that only verifies (#1066).

    ``None`` when nothing pins this head, which leaves the caller to probe exactly as it
    did before.

    A machine-dependent probe is right for a surface about to *dispatch* a panel. It is
    wrong for one checking evidence somebody else produced: ``keel evidence-verify`` and
    ``keel merge`` run wherever CI puts them, so a change juried on a workstation and
    checked on a bare runner had its own contract quietly rewritten — the panel item dropped
    from the required set and ``review-verdict-1..3`` demanded instead, holding it to a host
    bench nobody ever sat. Re-measuring answers "could *this* machine convene a panel"; the
    question is "what was this change reviewed by".

    **This function is I/O only, and deliberately holds no rule of its own.** Which source
    wins, what a blank head does, what a same-head record that says nothing about a panel
    means — all of it is :func:`keel.juryavail.pin`, the single authority on "what did this
    run ship under". Read that docstring; #1068 rounds 2–5 were each a rule written in one
    place and forgotten in its twin, and the last of them was the *precedence* living in
    the order of two ``if``-statements right here, where no reader thought to look for it.

    Everything below is the reading of the three artifacts that authority ranks:

    * the ``ship_run`` ledger entry for this pull request (already loaded by the caller,
      because one surface treats an unreadable ledger as fatal and the other does not);
    * the panel decision the run recorded in the closure comment it posted on the pull
      request (:func:`keel.evidence.shipped_panel_decision`) — the same statement as the
      ledger's, from the copy that travels, which is what makes the ledger's precedence
      mean anything on a host that cannot read ``.keel/state/`` (#1068 round 6);
    * whether a head-pinned jury verdict is posted on the pull request.

    The verdict is asked for only against a pinnable head:
    :func:`keel.evidence.panel_verdict_posted` documents that as its precondition, since it
    goes through :func:`keel.evidence._matches_head`, which reads a blank head as *no head
    filter* — right for counting evidence, wrong for a pin. Both sites ask the one
    predicate, :func:`keel.juryavail.is_pinnable_head`, so hardening it hardens both, and
    :func:`keel.juryavail.pin` refuses a blank head again on its own account rather than
    trusting this caller to have done it. The closure-comment read needs no such guard:
    it matches the marker's ``head`` against this one, so a blank head matches nothing.

    Trust is the evidence module's own rule at all three sources, and deliberately the
    same one: keel posts the closure comment on the operator's behalf, which is exactly the
    authority a posted jury verdict has — no more. An untrusted author's comment may not
    relax the contract in either shape.
    """
    # **The current head first, then each head it covers** (#1203). The panel decision is
    # a pin, and a pin removes requirements — so it keeps `juryavail`'s strict one-head
    # rule, asked once per head rather than widened. Every source it ranks (the ledger
    # record, the closure comment, a posted jury verdict) was written against the head
    # before the lesson landed; asked only about the landing's head, all three missed, the
    # pin came back `None`, and the caller *probed this machine* for the panel instead —
    # re-deriving the review contract from the landing host's availability, which is the
    # rewrite #1066 and #1068 exist to stop. The landing changes one file inside the sink,
    # never who reviewed the code, so a pin for a covered head is the ship's own statement.
    for head in (artifacts["head_sha"], *artifacts.get("covered_heads", ())):
        decision = juryavail.pin(
            ledger_record,
            head_sha=head,
            closure_panel_decision=evidence.shipped_panel_decision(
                artifacts["pr_comments"], head_sha=head
            ),
            panel_verdict_posted=juryavail.is_pinnable_head(head)
            and evidence.panel_verdict_posted(
                artifacts["pr_comments"],
                artifacts["pr_reviews"],
                head_sha=head,
                covered_heads=(),
            ),
        )
        if decision is not None:
            return decision
    return None


def _review_assignment(
    config: cfg.ProjectConfig,
    args: argparse.Namespace,
    *,
    tier: int | None,
    pinned: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The one resolution of ``knobs.team`` every review-aware command reads (#1014).

    Five commands resolve a review contract — ``ship``, ``plan``, ``review``,
    ``step-verify``, ``evidence-verify`` — and ``keel merge`` verifies evidence with a
    sixth. Each of them derived the reviewer bench independently, which was survivable
    only while the bench came from the risk tier alone. It stopped being survivable with
    ``knobs.team``: on a project whose ``review.by_tier."3"`` is ``jury``, ``keel ship``
    resolved ``review_panel: jury`` with **zero** reviewer slots while
    ``keel evidence-verify`` fell back to ``reviewer_count(3)`` and demanded
    ``review-verdict-1..3`` — a gate no run of that project could ever satisfy, because
    the two halves of one contract disagreed about who the reviewers were.

    So the resolution lives here, once, and every site calls it with the same inputs.
    Flags a given subcommand does not define read as absent (``getattr``) rather than
    being re-spelled per parser: ``keel merge`` has no ``--role``, and a reviewer bench
    must not depend on which command is asking.
    """
    review_delegates = tuple(getattr(args, "review_delegate", None) or ())
    # The probe #1066 asks for, at the one place all six surfaces pass through. It runs
    # *only* on a tier whose review policy is the panel, so a project that never convenes
    # one pays nothing and behaves exactly as before — and not at all when the caller
    # already knows what the ship measured (`_shipped_jury_availability`), because a
    # surface that only verifies must be held to that run's decision, not to this host's.
    availability = (
        pinned
        if pinned is not None
        else providerprobe.jury_availability(
            config, tier=tier, profile=getattr(args, "team_profile", None)
        )
    )
    return team.resolve_assignment(
        config.knobs.team,
        tier=tier,
        role=getattr(args, "role", None),
        default_count=ship.reviewer_count(tier or 2),
        reviewer_override=getattr(args, "reviewers", None),
        delegate=getattr(args, "delegate", None),
        review_delegates=review_delegates,
        host_agent=getattr(args, "host_agent", None) or agents.HOST_DEFAULT,
        legacy=agents.legacy_team_seats(config),
        # Recorded, never applied: the bench is a pure function of config + tier +
        # role + the explicit --reviewers / --review-delegate overrides.
        jury_disabled=bool(getattr(args, "no_jury", False)),
        jury_advisory=bool(getattr(args, "jury_advisory", False)),
        # A child ship inherits its parent's bench through these two (#1017). They are
        # read here rather than only on the batch commands because the batch hands them
        # *down*: a `--team` the child parses but does not resolve would staff the
        # parent's clusters and silently drop out of the child's own assignment.
        team_profile=getattr(args, "team_profile", None),
        effort=getattr(args, "effort", None),
        jury_availability=availability,
    )


def _effective_base_config(
    config: cfg.ProjectConfig, pr: int | None, root: str
) -> cfg.ProjectConfig:
    """``config`` with ``base_branch`` set from the pull request, when it has one (#1585).

    Called once, immediately after :func:`keel.config.load_config`, so every later
    read — :func:`_ship_base_ref`, the printed ``(base …)`` line, the CI summary,
    the ledger — names the same branch. The project value stays when there is no
    pull request, the lookup fails, or the name is empty or already that value.
    """
    if pr is None:
        return config
    repo = f"{config.owner}/{config.repo}" if config.owner and config.repo else None
    resolved = ship.effective_base_branch(
        config.base_branch, github.pr_base_ref_name(pr, repo=repo, cwd=root)
    )
    if resolved == config.base_branch:
        return config
    return dataclasses.replace(config, base_branch=resolved)


def _remote_base_ref(base_branch: str) -> str:
    """The remote-tracking name for the base branch — the one spelling of it.

    Separate from :func:`_ship_base_ref` because the *name* is shared and the
    *fallback* is not. A diff wants something to diff against; a verdict would
    rather decline than judge against the wrong ref.

    Spelled in full (:func:`keel.git.remote_tracking_ref`): a local branch named
    ``origin/<base>`` — which ``gh pr checkout`` creates for a pull request whose head
    branch is called that — outranks the remote-tracking ref under the short spelling, and
    the gates and the jury then diffed against it.
    """
    return git.remote_tracking_ref("origin", base_branch)


def _ship_base_ref(base_branch: str, root: str) -> str:
    """The base ref a command **diffs** against.

    ``origin/<base>`` when the remote-tracking ref resolves, else the configured local
    branch, which keeps dry-run and offline repositories fail-soft — each spelled in full,
    ``refs/remotes/origin/<base>`` and ``refs/heads/<base>``, because git resolves a short
    name through ``refs/tags/`` first and a tag called ``main`` would otherwise stand in
    for the branch. Three commands used
    to spell this three ways — ``keel ship`` through here, ``keel run-gates`` with the
    local branch, and ``_gather_branch_facts`` with a bare remote ref and no fallback —
    and `_gate_runner` runs the **jury** on the resulting diff, so the same jury on the
    same branch at the same head received different input depending on the entry point.
    After a base merge, ``<base>...HEAD`` carries the commits that merge brought in;
    ``origin/<base>...HEAD`` carries only the branch's own (#1184, #1174).

    **keel does not fetch.** This prefers whatever the checkout already has, so a
    worktree that has not fetched in a week prefers a week-old ref over a local branch
    the operator may keep current. Keeping the ref fresh belongs to whatever drives
    keel; a fetch here would put a network call inside a diff.
    """
    remote_ref = _remote_base_ref(base_branch)
    # Asked of the exact ref: a missing tracking ref lets `rev-parse` answer with a local
    # branch literally named `refs/remotes/origin/<base>` (#1223). When the exact ref
    # exists, git's own lookup finds it first, so the name is safe to hand to `diff`.
    return remote_ref if git.resolve_ref(remote_ref, cwd=root) else f"refs/heads/{base_branch}"


def _ship_target_head(
    args: argparse.Namespace, config: cfg.ProjectConfig, transport
) -> tuple[str | None, str | None]:
    """The pull request head commit ``keel ship`` should diff, or a refusal (#1589).

    Returns ``(head_sha, refusal)``:
    - ``(None, None)`` when no pull request is targeted (diff local ``HEAD``).
    - ``(sha, None)`` when ``--head-sha`` is given or ``--pr`` resolves via ``gh``.
    - ``(None, reason)`` when ``--pr`` is given without ``--head-sha`` and the PR head
      cannot be read (failed/blank ``gh`` lookup or non-``gh`` transport).
    """
    explicit = getattr(args, "head_sha", None)
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip(), None
    if args.pr is not None:
        oid: str | None = None
        if transport.name == "gh":
            repo = f"{config.owner}/{config.repo}" if config.owner and config.repo else None
            oid = github.pr_head_ref_oid(args.pr, repo=repo, cwd=args.root)
        if oid and oid.strip():
            return oid.strip(), None
        return None, f"could not read the PR head for #{args.pr}; pass --head-sha"
    return None, None


def _resolve_ship_diff_refs(
    args: argparse.Namespace, config: cfg.ProjectConfig, transport
) -> tuple[str, str, str | None]:
    """Resolve ``(base_ref, head_ref, refusal)`` for ``keel ship`` (#1589).

    When a PR head is targeted (``--head-sha``, or ``headRefOid`` for ``--pr``), ensures
    both the head commit and the base ref exist locally — fetching them from ``origin``
    when missing — so the diff compares ``<base>...<head-sha>`` instead of the local
    checkout's ``HEAD``. If the PR head cannot be read or the commit still cannot be
    fetched, refuses with a clear message instead of silently diffing ``HEAD``.

    Post-merge ledger-only recording (``--pull-request`` without ``--pr``) uses the head
    when it is locally available and stays fail-soft otherwise, because the PR branch may
    have been deleted after a squash-merge.
    """
    base_ref = _ship_base_ref(config.base_branch, args.root)
    target_head, target_refusal = _ship_target_head(args, config, transport)
    if target_refusal is not None:
        return base_ref, "HEAD", target_refusal
    if target_head is None:
        return base_ref, "HEAD", None

    ledger_only = args.pr is None and getattr(args, "ledger_pr", None) is not None
    resolved_head = git.rev_parse(f"{target_head}^{{commit}}", cwd=args.root)
    base_missing = git.rev_parse(base_ref, cwd=args.root) is None

    if not ledger_only and (resolved_head is None or base_missing):
        if git.remote_url("origin", cwd=args.root):
            git.fetch("origin", config.base_branch, cwd=args.root)
            base_ref = _ship_base_ref(config.base_branch, args.root)
            if resolved_head is None:
                git.fetch_commit("origin", target_head, pr=args.pr, cwd=args.root)
                resolved_head = git.rev_parse(f"{target_head}^{{commit}}", cwd=args.root)

    if resolved_head is not None:
        return base_ref, resolved_head, None
    if ledger_only:
        return base_ref, "HEAD", None
    checkout_head = git.rev_parse("HEAD", cwd=args.root)
    if checkout_head is not None:
        return (
            base_ref,
            target_head,
            f"checkout is at {checkout_head}, PR head is {target_head}; "
            f"run from a worktree at {target_head}",
        )
    return (
        base_ref,
        target_head,
        f"PR head {target_head} is not present locally and checkout HEAD is unreadable; "
        f"run from a worktree at {target_head}",
    )


@contextlib.contextmanager
def _ship_gate_cwd(
    root: str, diff_head: str
) -> Iterator[tuple[str | None, dict[str, str] | None, str | None]]:
    """Working directory and env for command gates during ``keel ship`` (#1589).

    When ``diff_head`` is a resolved commit that differs from the checkout's ``HEAD``,
    checks it out into a temporary detached worktree and removes it on exit so command
    gates run on the PR head tree rather than the operator's checkout. If the worktree
    cannot be created, yields ``(None, None, refusal)`` so ``_cmd_ship`` refuses before
    running any gate. When ``diff_head`` is ``"HEAD"`` or already matches the checkout's
    ``HEAD``, yields ``(root, None, None)`` with no worktree.
    """
    if diff_head == "HEAD":
        yield root, None, None
        return
    checkout_head = git.rev_parse("HEAD", cwd=root)
    if checkout_head == diff_head:
        yield root, None, None
        return
    with tempfile.TemporaryDirectory(prefix="keel-ship-gates-", ignore_cleanup_errors=True) as d:
        scratch, hooks = os.path.join(d, "worktree"), os.path.join(d, "hooks")
        os.mkdir(hooks)
        added = git.worktree_add_detached(scratch, diff_head, hooks_path=hooks, cwd=root)
        if not added.ok:
            where = checkout_head if checkout_head is not None else "unknown HEAD"
            yield (
                None,
                None,
                f"checkout is at {where}, PR head is {diff_head}; "
                f"run from a worktree at {diff_head}",
            )
            return
        try:
            yield scratch, git.scratch_env(), None
        finally:
            git.worktree_remove(scratch, cwd=root)


def _ship_rerecord_command(
    args: argparse.Namespace,
    *,
    command: str,
    run_id: str | None,
    approved_scopes: tuple[str, ...],
    approval_operator: str | None,
    consent_mode: str,
    head_sha: str | None,
) -> str:
    """Build the ``keel ship`` command that records a gates-pass without a capture marker."""
    parts = ["keel", command, shlex.quote(args.path)]
    if args.root and args.root != ".":
        parts += ["--root", shlex.quote(args.root)]
    parts += ["--live", "--append-ledger"]
    for flag, val in (
        ("--run-id", run_id),
        ("--issue", args.issue),
        ("--pr", args.pr),
        ("--pull-request", args.ledger_pr if args.pr is None else None),
        ("--branch", args.branch),
        ("--head-sha", head_sha),
        ("--capture-status", CAPTURE_STATUS_NOT_RUN),
        ("--implementer", args.implementer),
        ("--approve-scope", ",".join(approved_scopes) if approved_scopes else None),
        ("--operator", approval_operator),
        ("--consent-mode", consent_mode if consent_mode != "explicit" else None),
    ):
        if val is not None and val != "":
            token = str(val)
            parts += [flag, token if token == "<new-run-id>" else shlex.quote(token)]
    return " ".join(parts)


def _cmd_ship(args: argparse.Namespace) -> int:
    if args.dry_run and args.live:
        print("--dry-run and --live cannot be used together", file=sys.stderr)
        return 1
    command = getattr(args, "ship_command", "ship")
    profile = "compound" if args.compound or args.profile == "compound" else "standard"

    try:
        config = cfg.load_config(args.path)
    except FileNotFoundError:
        print(f"no such config: {args.path}", file=sys.stderr)
        return 1
    except cfg.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    config = _effective_base_config(config, args.pr, args.root)

    if wizardrun.run_option_wizard(args, config, command=command) != 0:
        return 1

    loaded, problems = load_extensions(config, args.root, strict=False)
    for prob in problems:
        print(f"  ! extension not loaded: {prob}", file=sys.stderr)

    requirement = _capability_requirement(command, config, loaded, pr=args.pr)
    report = runtime.detect(args.root)
    evaluation = runtime.evaluate(requirement, report)
    if not evaluation.ok:
        print(evaluation.render(), file=sys.stderr)
        return 1
    transport = github_transport.resolve(report)
    if args.pr is not None and not transport.supports("check_runs"):
        print(transport.render(), file=sys.stderr)
        print("missing required GitHub transport capability: check_runs", file=sys.stderr)
        return 1
    try:
        approved_scopes, approval_source, approval_operator, consent_mode = _approved_consent(
            args, config, _has_live_consent_scope(args, command, config, requirement, loaded)
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    mode = tdd.resolve_mode(config.knobs.implement_mode, flag=args.tdd)
    loop_policy = loop.resolve(
        config.knobs.loop,
        flag=getattr(args, "loop", False),
        implement_mode=mode.name,
        # `keel plan` has no such flag, so ask rather than assume (#1173).
        max_iterations=getattr(args, "max_iterations", None),
    )
    loop_problem = loop.iteration_problem(loop_policy, getattr(args, "loop_iteration", None) or ())
    if loop_problem:
        # The closure comment asserts these as evidence; a contradictory record is refused
        # before the ledger says it happened.
        print(f"--loop-iteration: {loop_problem}", file=sys.stderr)
        return 2
    try:
        plan = orch.build_plan(config, loaded, implement_mode=mode.name)
    except gates.GateError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    contract = contracts.build_command_contract(
        command=command,
        profile=profile,
        config=config,
        loaded=loaded,
        plan=plan,
        requirement=requirement,
        evaluation=evaluation,
        transport=transport,
        extension_problems=tuple(problems),
        dry_run=not args.live,
        approved_consent_scopes=approved_scopes,
        consent_approval_source=approval_source,
        consent_mode=consent_mode,
        operator=approval_operator,
        target=args.target or (f"PR #{args.pr}" if args.pr is not None else None),
        reviewer_override=args.reviewers,
        review_comments=args.review_comments,
        jury=args.jury,
        no_jury=args.no_jury,
        jury_advisory=args.jury_advisory,
        issue_title=args.issue_title,
        issue_body=args.issue_body,
        issue_labels=_issue_labels(args),
        enforce_intake=bool(args.live),
        role=args.role,
        delegate=args.delegate,
        review_delegates=tuple(args.review_delegate),
        # The preflight contract is the only one an operator sees when the run halts
        # before gates (a consent gap, a contradictory ledger flag pair). Built without
        # these, a halted run printed a contract naming no team while a completed run
        # printed one naming a team, from the identical command line.
        effort=args.effort,
        team_profile=args.team_profile,
        host_agent=args.host_agent or agents.HOST_DEFAULT,
        tdd_override=args.tdd,
        loop_override=getattr(args, "loop", False),
        loop_budget=getattr(args, "max_iterations", None),
        # The preflight contract is built before s5 classifies, so its tier is
        # unresolved and no tier's policy can be the panel yet; this probes only when
        # a `review.default: jury` — or the `--team` profile's own `review` — makes the
        # panel the review whatever the tier turns out to be (#1066).
        jury_availability=providerprobe.jury_availability(
            config, tier=None, profile=args.team_profile
        ),
    )
    consent_ok, consent_message = consent.assert_operator_consent(contract["operator_consent"])
    if not consent_ok:
        if args.json:
            print(
                json.dumps(
                    {
                        "contract": contract,
                        "error": consent.missing_consent_reason(contract["operator_consent"]),
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
        else:
            print(consent_message, file=sys.stderr)
        return 1
    intake_record = contract["issue_intake"]
    if args.live and _issue_context_provided(args) and intake_record:
        if not intake_record["can_mutate_code"]:
            message = f"issue intake: {intake_record['status']} — {intake_record['reason']}"
            if args.json:
                print(
                    json.dumps({"contract": contract, "error": message}, indent=2, sort_keys=True)
                )
            else:
                print(message, file=sys.stderr)
                for question in intake_record["questions"]:
                    print(f"  question: {question}", file=sys.stderr)
            return 1
    if args.live and args.append_ledger and args.capture_status is None:
        cmd = _ship_rerecord_command(
            args,
            command=command,
            run_id=args.run_id,
            approved_scopes=approved_scopes,
            approval_operator=approval_operator,
            consent_mode=consent_mode,
            head_sha=args.head_sha,
        )
        message = (
            "--capture-status is required when --live --append-ledger is used; "
            "for a gates record before capture (s11), pass "
            f"--capture-status {CAPTURE_STATUS_NOT_RUN}: `{cmd}`"
        )
        if args.json:
            print(json.dumps({"contract": contract, "error": message}, indent=2, sort_keys=True))
        else:
            print(message, file=sys.stderr)
        return 1
    if args.capture_status == CAPTURE_STATUS_NOT_RUN and args.capture_artifact:
        # An artifact is the proof an `applied` capture produced something, so the
        # pair states both that no capture happened and that here is its output.
        # The ledger is evidence; a record contradicting itself is worse than a
        # record that says less, and reconcile would have to pick a side.
        message = (
            f"--capture-artifact contradicts --capture-status {CAPTURE_STATUS_NOT_RUN}: "
            "a run that never reached capture produced no artifact"
        )
        if args.json:
            print(json.dumps({"contract": contract, "error": message}, indent=2, sort_keys=True))
        else:
            print(message, file=sys.stderr)
        return 1
    run_context_warnings = _run_context_warnings(args)
    if args.live and args.append_ledger and args.strict_run_context and run_context_warnings:
        message = "; ".join(run_context_warnings)
        if args.json:
            print(json.dumps({"contract": contract, "error": message}, indent=2, sort_keys=True))
        else:
            print(message, file=sys.stderr)
        return 1

    if args.pr is not None and transport.name == "gh":
        # #1504: a missing agent:/model: label was first found at `keel merge`, after the
        # whole CI wait. The label is on the pull request already, so say so now.
        early_labels = github.pr_labels(
            args.pr,
            repo=f"{config.owner}/{config.repo}" if config.owner and config.repo else None,
            cwd=args.root,
        )
        governed, ledger_implementer, pr_context = (
            _ship_pr_governance(args, config, early_labels)
            if early_labels is not None
            else (False, None, None)
        )
        if governed:
            early = evidence.early_attribution_check(
                early_labels, pr=args.pr, implementer=args.implementer or ledger_implementer
            )
            if early["errors"] or early["warnings"]:
                report_text = _attribution_report(early, pr=args.pr)
                if early["ok"] or not args.live:
                    print(f"warning: {report_text}", file=sys.stderr)
                elif args.json:
                    print(
                        json.dumps(
                            {"contract": contract, "error": report_text}, indent=2, sort_keys=True
                        )
                    )
                    return 1
                else:
                    print(report_text, file=sys.stderr)
                    return 1
            substance = _ship_insubstantial_problem(pr_context)
            if substance:
                if not args.live:
                    print(f"warning: {substance}", file=sys.stderr)
                elif args.json:
                    print(
                        json.dumps(
                            {"contract": contract, "error": substance}, indent=2, sort_keys=True
                        )
                    )
                    return 1
                else:
                    print(substance, file=sys.stderr)
                    return 1
    # The local base branch may lag behind the remote after a branch merged the
    # current base.  Use the fetched remote tip as the canonical comparison point
    # so ledger/closure files describe this branch's net change, not the commits
    # imported by that merge (#1174).  When assessing a PR head (#1589), diff
    # against that commit rather than the local checkout's HEAD.
    base_ref, diff_head, head_refusal = _resolve_ship_diff_refs(args, config, transport)
    if head_refusal is not None:
        if args.json:
            print(
                json.dumps({"contract": contract, "error": head_refusal}, indent=2, sort_keys=True)
            )
        else:
            print(head_refusal, file=sys.stderr)
        return 1
    resolved_head_sha = diff_head if diff_head != "HEAD" else args.head_sha
    changed_read = git.changed_files(base_ref, diff_head, cwd=args.root)
    # None means git could not be read. Classify fail-closed to the strictest tier
    # rather than letting an unreadable diff look like an empty one — an empty list
    # classifies as TIER-2 and would silently drop a reviewer and the gating jury.
    changed_unreadable = changed_read is None
    changed = changed_read or []
    # Same source as `changed`, so the tier is decided from one view of the change:
    # an unreadable diff yields {} and every path keeps the tier it already had.
    diff_text = git.diff(base_ref, diff_head, cwd=args.root)
    artifacts_patches = classify.split_unified_diff(diff_text)
    tier = (
        classify.UNKNOWN_TIER
        if changed_unreadable
        else classify.tier_for_files(
            changed,
            tier3_globs=config.knobs.tier3_globs,
            docs_globs=config.knobs.docs_gate_paths,
            allowlist_globs=config.knobs.docs_only_allowlist,
            patches=artifacts_patches,
        )
    )
    review_contract = ship.resolve_review_contract(
        tier=tier,
        reviewer_override=args.reviewers,
        review_comments=args.review_comments,
        gates=config.gates,
        policy_pack=config.policy_pack,
        jury=args.jury,
        no_jury=args.no_jury,
        jury_advisory=args.jury_advisory,
        require_distinct_vendors=config.knobs.evidence_require_distinct_vendors,
        # The jury gate runs off this contract's mode, so it has to see the same team
        # the assessment below resolves — otherwise the gate runs gating on a project
        # whose policy said advisory.
        assignment=_review_assignment(config, args, tier=tier),
    )
    # unreachable: orch.build_plan() above already calls plan_gates and surfaces GateError.
    try:
        specs = gates.plan_gates(config, loaded, implement_mode=mode.name)
    except gates.GateError as exc:  # pragma: no cover - defensive duplicate of the build_plan guard
        print(str(exc), file=sys.stderr)
        return 1
    has_jury_gate = any(spec.kind == "builtin" and spec.id == gates.JURY_ID for spec in specs)
    jury_head_sha = (
        (diff_head if diff_head != "HEAD" else (git.rev_parse("HEAD", cwd=args.root) or "HEAD"))
        if has_jury_gate
        else None
    )
    posted = _posted_panel(
        args,
        config,
        specs,
        transport,
        gating=review_contract["jury"]["mode"] == "gating",
        review_contract=review_contract,
        head_sha=resolved_head_sha,
    )
    with _ship_gate_cwd(args.root, diff_head) as (gate_cwd, gate_env, worktree_refusal):
        if worktree_refusal is not None:
            if args.json:
                print(
                    json.dumps(
                        {"contract": contract, "error": worktree_refusal},
                        indent=2,
                        sort_keys=True,
                    )
                )
            else:
                print(worktree_refusal, file=sys.stderr)
            return 1
        outcomes, tdd_result = _run_planned_gates(
            specs,
            _gate_runner(
                args.root,
                diff_text,
                command_cwd=gate_cwd,
                command_env=gate_env,
                jury_mode=review_contract["jury"]["mode"],
                timeout=config.knobs.gate_timeout_s,
                posted_panel=posted[1] if posted is not None else None,
                head_sha=jury_head_sha,
                base_facts=(
                    _pr_base_facts(
                        config,
                        args.pr if args.pr is not None else args.ledger_pr,
                        root=args.root,
                        transport=transport,
                    )
                    if has_jury_gate and posted is None
                    else None
                ),
            ),
            config=config,
            root=args.root,
            head_ref=diff_head,
        )
    outcomes = gates.mark_jury_reused(outcomes, posted[0] if posted is not None else None)
    recorded_results = dict(getattr(args, "gate_result", None) or ())
    planned = {spec.id for spec in specs}
    unknown = sorted(set(recorded_results) - planned)
    if unknown:
        print(f"--gate-result names no planned gate: {', '.join(unknown)}", file=sys.stderr)
        return 1
    outcomes, rejected = gates.apply_recorded_results(outcomes, recorded_results)
    if rejected:
        # Refuse loudly: keel ran these and has a measured verdict. Silently discarding
        # the flag would leave the operator believing they recorded something.
        print(
            f"--gate-result cannot override a gate keel executed: {', '.join(rejected)}",
            file=sys.stderr,
        )
        return 1
    verdict = fnd.summarize(gates.collect_findings(outcomes))
    read_ci = bool(args.pr) and transport.name == "gh"
    ci_conclusion = github.ci_conclusion(args.pr, cwd=args.root) if read_ci else None
    # Read the *names* too, not just the conclusions: "everything passed" and "the
    # workflows this project declares actually ran" are different questions, and
    # only the second one can be answered against knobs.ci_workflows (#675).
    ci_names = github.ci_check_names(args.pr, cwd=args.root) if read_ci else None
    # Workflow names, not job names: knobs.ci_workflows is keyed "CI" while the
    # rollup reports "test (py3.13 / ubuntu-latest)".
    ci_wf_names = github.ci_workflow_names(args.pr, cwd=args.root) if read_ci else None

    # #1155: the read side of capture. Measured here because it reads directories,
    # and handed to `assess` the way `jury_availability` is — the assessment stays
    # pure and the contract carries one section both briefs render.
    retrieved_learnings = _retrieve_learnings(args, config, changed_read)
    a = ship.assess(
        # None-preserving on purpose: assess classifies an unreadable diff fail-closed,
        # and collapsing it to [] here is what made this whole guard inert.
        changed_files=changed_read,
        gate_verdict=verdict,
        tier3_globs=config.knobs.tier3_globs,
        docs_globs=config.knobs.docs_gate_paths,
        allowlist_globs=config.knobs.docs_only_allowlist,
        # The same patches the review contract was resolved from, so the tier the
        # assessment prints is the tier the evidence gate enforces (#845).
        patches=artifacts_patches,
        timezone=config.timezone,
        merge_window=config.merge_window,
        merge_window_mode=config.merge_window_mode,
        ci_conclusion=ci_conclusion,
        ci_check_names=ci_names,
        ci_workflow_names=ci_wf_names,
        ci_workflows=config.knobs.ci_workflows,
        is_blocker=args.hotfix,
        # A required gate nobody dispatched has produced no verdict, so the assessment
        # must not report "clear to merge": `keel merge` will refuse the record, and
        # without this the operator is told the run is clean and given no reason why.
        unrun_blocking_gates=gates.unrun_blocking(outcomes),
        reviewer_override=args.reviewers,
        review_comments=args.review_comments,
        gates=config.gates,
        policy_pack=config.policy_pack,
        jury=args.jury,
        no_jury=args.no_jury,
        jury_advisory=args.jury_advisory,
        team=config.knobs.team,
        legacy_agents=agents.legacy_team_seats(config),
        role=args.role,
        delegate=args.delegate,
        review_delegates=tuple(args.review_delegate),
        team_profile=args.team_profile,
        effort=args.effort,
        # The same measurement `_review_assignment` took above, handed to the resolver
        # that produces the *assessed* contract — the one the ledger, the closure comment
        # and `evidence-verify` all read (#1066).
        jury_availability=review_contract["jury"]["availability"],
        host_agent=args.host_agent or agents.HOST_DEFAULT,
        require_distinct_vendors=config.knobs.evidence_require_distinct_vendors,
        learnings=retrieved_learnings,
    )
    contract["review_merge_contract"] = a.review_contract
    # The same block at the top level, because the s4 implement brief is composed
    # before any reviewer exists and must not have to read the review contract to
    # find its own section.
    contract["learnings"] = retrieved_learnings
    # The tier is only known once the diff has been read, so the assignment the plan
    # rendered against an unresolved tier is superseded by the one the assessment
    # resolved against the real one.
    contract["assignment"] = a.assignment
    # …and so are the two blocks *derived* from the review contract. `evidence` and
    # `step_verification` are built by `build_command_contract` at the unresolved tier;
    # leaving them there published one JSON document holding `reviewers.count: 0` with a
    # gating jury next to an evidence block demanding two review verdicts, and the
    # adapters read the evidence block, not the reviewer count.
    contract["evidence"] = evidence.contract_as_dict(a.review_contract, dry_run=not args.live)
    contract["step_verification"] = stepverifier.contract_as_dict(
        a.review_contract, dry_run=not args.live
    )
    ledger_path = ledger.resolve_path(args.root, config)
    try:
        existing_ledger_records = ledger.read_records(ledger_path, warn=_ledger_warning)
    except ledger.LedgerError as exc:
        print(f"invalid ledger {ledger_path}: {exc}", file=sys.stderr)
        return 1
    try:
        run_control_events = (
            _read_json_list(args.run_events_file, missing_ok=True) if args.run_events_file else []
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    run_control_report = runcontrols.evaluate_run_controls(
        run_control_events,
        max_work_units=args.max_rounds or runcontrols.DEFAULT_RUN_BUDGET,
    )
    # The same events say *who* ran each round, which is what lets the closure comment
    # name the seat an s9 escalation handed the fix to (#1016).
    run_fix_attribution = runcontrols.fix_attribution(run_control_events)
    # The built-in capture extension (#1154). `policy_pack.capture.learning.sink`
    # names a directory of Markdown; keel renders the document and writes it, and
    # the path becomes `capture.artifact` — which is already the field that makes
    # an `applied` capture provable rather than asserted. An operator-supplied
    # `--capture-artifact` is recorded as given, sink or no sink (see below).
    # Resolved once, so the document the sink writes and the record the ledger
    # appends fingerprint the same lesson.
    capture_facts = _capture_issue_facts(args)
    capture_changed = _capture_changed_files(args, config, changed_read)
    capture_status_value = _resolved_capture_status(args.capture_status)
    # **Ask the clash first.** The append no-ops when this (PR, head) already
    # carries a marker and this run would write another, and the write ran before
    # that was known — so a retry whose fingerprint had moved (a `gh` outage on the
    # first attempt, a label fetched on the second) scattered a second document into
    # the sink, possibly a shared knowledge folder, that no ledger record would ever
    # name. A `--capture-status not-run` record writes no marker (`capture_status_value`
    # is `None`), so it never clashes (#1507).
    capture_clash = (
        ledger.capture_marker_for_head(
            existing_ledger_records,
            pr_number=args.ledger_pr or args.pr,
            head_sha=resolved_head_sha,
        )
        if args.append_ledger and args.live and capture_status_value is not None
        else None
    )
    # **A named artifact is recorded, not written again** (#1203). With an in-repo sink
    # the lesson is written and landed on the pull request at s10 by `keel capture-land
    # --write`, and s11 records it by passing that path. Writing here as well rendered a
    # second copy into the primary checkout after the merge — untracked, so the next
    # `git pull` bringing the landed one refuses to overwrite it, or, a day later, under
    # a second filename that no landing would ever carry.
    capture_write = (
        None
        if capture_clash is not None or args.capture_artifact
        else _write_learning_sink(
            args,
            config,
            capture_changed,
            existing_ledger_records,
            outcomes,
            capture_facts,
            head_sha=resolved_head_sha,
        )
    )
    capture_reason_value = args.capture_reason
    capture_artifact_value = args.capture_artifact
    if capture_write is not None:
        if capture_write["ok"]:
            capture_artifact_value = capture_write["path"]
        else:
            # Fail-soft, as the capture contract requires: a sink that cannot be
            # written does not touch the merge, it downgrades the claim.
            capture_status_value = "skipped"
            capture_reason_value = "capability-unavailable"
            capture_artifact_value = None
    ledger_record = ledger.build_ship_run_record(
        command=command,
        base_branch=config.base_branch,
        # None-preserving, as into `assess`: the record must not claim an empty diff on
        # a run that could not read one.
        changed_files=changed_read,
        declared_files=args.declared_file,
        outcomes=outcomes,
        verdict=verdict,
        assessment=a,
        issue_intake=contract.get("issue_intake"),
        target=args.target or (f"PR #{args.pr}" if args.pr is not None else None),
        run_id=args.run_id,
        issue_number=args.issue,
        pr_number=args.ledger_pr or args.pr,
        branch=args.branch,
        head_sha=resolved_head_sha,
        capture_status=capture_status_value,
        capture_not_run=args.capture_status == CAPTURE_STATUS_NOT_RUN,
        capture_reason=capture_reason_value,
        capture_artifact=capture_artifact_value,
        # The same list the document was written from, so the sink and the ledger
        # fingerprint one lesson. They did not: the sink got the host's PR files
        # while the record kept hashing the empty post-merge diff, and a second run
        # then wrote a second file while recording it as a duplicate of the first.
        capture_changed_files=capture_changed,
        # What was surfaced, so a later run can tell a lesson nobody had from one
        # that was put in front of the implementer and still not applied (#1155).
        capture_retrieved=retrieved_learnings["fingerprints"],
        issue_title=capture_facts[0],
        issue_labels=capture_facts[2],
        existing_records=existing_ledger_records,
        config=config,
        implementer=args.implementer,
        fix_attribution=run_fix_attribution,
        reviewer_agents=args.reviewer_agent,
        tester=args.tester,
        host_agent=args.host_agent,
        transport=args.transport or transport.name,
        profile=profile,
        jury_mode=a.review_contract["jury"]["mode"],
        # …and, when the tier named a panel, what the availability probe found (#1066).
        # The ledger is what the closure comment is rendered from, so recording it here
        # is what lets the posted comment say the panel was unavailable and a host bench
        # reviewed instead, rather than leaving a reader to infer it from a seat count.
        jury_panel=a.review_contract["jury"]["availability"],
        implement_mode=mode.name if mode.is_tdd else None,
        implement_phases=tdd.phase_records(
            tdd_result,
            implementers=tdd.phase_implementers(
                getattr(args, "phase_implementer", None) or (),
                default=args.implementer,
            ),
        ),
        # The s4 iteration loop (#1165): the policy this run resolved and the iterations
        # the orchestrator reported, or `None` when it neither configured nor ran one.
        implement_loop=loop.iteration_block(
            loop_policy,
            getattr(args, "loop_iteration", None) or (),
            implementer=args.implementer,
        ),
        consent_status=contract["operator_consent"]["status"],
        consent_scopes=contract["operator_consent"]["effective_approved_scope"],
        run_controls=run_control_report,
    )
    try:
        ledger_record = ledger.sanitize_record(ledger_record, config)
    except ledger.redaction.RedactionError as exc:
        message = f"capture redaction policy invalid; skipping ledger append: {exc}"
        if args.append_ledger and args.live:
            if args.json:
                print(
                    json.dumps({"contract": contract, "error": message}, indent=2, sort_keys=True)
                )
            else:
                print(message, file=sys.stderr)
            return 1
        fallback = ledger.redaction.sanitize(
            ledger_record,
            ledger.redaction.policy_from_config(config, strict=False),
        )
        ledger_record = dict(fallback.value)
        ledger_record["redaction"] = {
            "schema_version": ledger.redaction.REDACTION_SCHEMA_VERSION,
            "status": "partial",
            "reason": "invalid-policy",
            "rules": fallback.audit["rules"],
            "redaction_count": fallback.audit["redaction_count"],
        }
    ledger_result = {
        "contract": contract["run_ledger"],
        "path": str(ledger_path),
        "appended": False,
        "record": ledger_record,
        "warnings": [
            *run_context_warnings,
            *_implementer_vocabulary_warnings(args, config),
        ],
    }
    if args.append_ledger and args.live:
        clash = capture_clash or ledger.existing_capture_marker(
            existing_ledger_records, ledger_record
        )
        if clash is None:
            ledger.append_record(ledger_path, ledger_record)
            ledger_result["appended"] = True
        else:
            # A second marker for this PR would make capture-verify refuse the session
            # and capture-reconcile refuse to repair it — recoverable only by hand. The
            # append is the natural retry after a crash mid-s11, so it no-ops instead.
            ledger_result["skipped"] = "duplicate-capture-marker"
            ledger_result["existing_run_id"] = clash.get("run_id")
            ledger_result["rerecord_command"] = _ship_rerecord_command(
                args,
                command=command,
                run_id="<new-run-id>",
                approved_scopes=approved_scopes,
                approval_operator=approval_operator,
                consent_mode=consent_mode,
                head_sha=resolved_head_sha,
            )

    if args.json:
        print(
            json.dumps(
                {
                    "contract": contract,
                    "result": contracts.ship_result_as_dict(
                        changed_files=changed_read,
                        outcomes=outcomes,
                        verdict=verdict,
                        assessment=a,
                        issue_intake=contract.get("issue_intake"),
                        run_ledger=ledger_result,
                        base_facts=config.knobs.team.jury_base_facts is True,
                    ),
                },
                indent=2,
                sort_keys=True,
            )
        )
        if run_control_report["hard_halt"]:
            return 1
        return 0 if a.merge.action != "block" else 1

    name = config.repo or config.extends
    print(f"keel {command} — {name}  (base {config.base_branch})")
    if changed_unreadable:
        # Never let this be silent: the tier below was forced, not measured.
        print("  changed files : UNREADABLE (git diff failed) — classified TIER-3 fail-closed")
    else:
        print(f"  changed files : {len(changed)}")
    print(f"  profile       : {contract['workflow_profile']['profile']}")
    print(f"  risk tier     : TIER-{a.tier}  → {a.reviewers} reviewer(s)")
    jury_state = a.review_contract["jury"]["mode"]
    print(f"  review posts  : {a.review_contract['posting']['mode']}")
    print(f"  jury          : {jury_state} ({a.review_contract['jury']['reason']})")
    window = "OPEN" if a.window_open else f"CLOSED ({config.merge_window_mode}, night no-merge)"
    print(f"  merge window  : {window}")
    if a.ci_ran is False:
        # Print the count rather than a bare word: "0 checks" is the fact an
        # operator needs, and it used to be indistinguishable from "passing".
        ci_str = "NO CHECKS RAN (0 reported) — nothing verified this commit"
    elif a.ci_pending:
        ci_str = "pending"
        if ci_names is not None:
            ci_str += f" ({len(ci_names)} check{'' if len(ci_names) == 1 else 's'})"
    elif a.ci_ok is None:
        ci_str = "unknown"
    else:
        ci_str = "passing" if a.ci_ok else "FAILING"
        if ci_names is not None:
            ci_str += f" ({len(ci_names)} check{'' if len(ci_names) == 1 else 's'})"
    print(f"  ci            : {ci_str}")
    if a.missing_workflows:
        print(f"  ci MISSING    : {', '.join(a.missing_workflows)} (declared, never ran)")
    print(f"  github        : {transport.name}")
    print(f"  consent       : {contract['operator_consent']['status']}")
    print(f"  intake        : {intake.format_status(intake_record)}")
    print(f"  run ledger    : {ledger_result['path']}")
    print(f"  run controls  : {run_control_report['status']}")
    if args.append_ledger:
        if ledger_result.get("skipped") == "duplicate-capture-marker":
            print(
                "  ledger append : skipped — this head already has a capture marker "
                f"(run {ledger_result['existing_run_id']}); a second one on the same "
                "head would block capture-verify with no automated repair; "
                "to re-record gates on this head without a capture marker: "
                f"`{ledger_result['rerecord_command']}`"
            )
        else:
            print(f"  ledger append : {'yes' if ledger_result['appended'] else 'dry-run/no-live'}")
    for warning in ledger_result["warnings"]:
        print(f"  run context   : warning: {warning}")
    if intake_record["questions"]:
        print(f"  questions     : {len(intake_record['questions'])}")
    if transport.degraded:
        print(f"  github degraded: {', '.join(transport.degraded)}")
    for o in outcomes:
        print(f"  gate {o.gate:<14} {_gate_status(o)}")
    if evaluation.missing_optional:
        print(f"  degraded opt. : {', '.join(evaluation.missing_optional)}")
    if a.halted:  # pragma: no cover - display only; logic covered in ship.assess tests
        print("  pipeline      : HALTED (merge window paused)")
    if a.bypassed_window:  # pragma: no cover - display only; logic covered in ship.assess
        print("  audit         : hotfix bypassed the merge window")
    print(f"  decision      : {a.merge.action.upper()} — {a.merge.reason}")
    print("  note: dry assessment; live merge (s10) needs a configured runner (git + gh auth).")
    if run_control_report["hard_halt"]:
        print(
            f"run controls halted: {run_control_report['reason']['reason']}",
            file=sys.stderr,
        )
        return 1
    if a.merge.action == "block":
        print(f"ship blocked: {a.merge.reason}", file=sys.stderr)
        return 1
    return 0


def _cmd_ledger(args: argparse.Namespace) -> int:
    try:
        config = cfg.load_config(args.path)
    except FileNotFoundError:
        print(f"no such config: {args.path}", file=sys.stderr)
        return 1
    except cfg.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    contract = ledger.ledger_contract_as_dict(config)
    path = ledger.resolve_path(args.root, config)
    try:
        # Every kind this keel knows: the ledger, as written (#1400).
        records = ledger.read_records(path, warn=_ledger_warning, kinds=ledger.KNOWN_RECORD_TYPES)
    except ledger.LedgerError as exc:
        print(f"invalid ledger {path}: {exc}", file=sys.stderr)
        return 1
    if args.limit is not None:
        records = records[-args.limit :]
    by_type = {
        kind: sum(1 for record in records if record["record_type"] == kind)
        for kind in ledger.RECORD_TYPES
    }
    payload = {
        "contract": contract,
        "path": str(path),
        "status": "present" if path.exists() else "missing",
        "records": records,
        "record_count": len(records),
        "record_types": by_type,
        "capture_health": ledger.capture_health_summary(records),
    }
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"keel ledger — {payload['status']}  {path}")
        print(f"  schema        : {contract['schema_version']}")
        print(f"  records       : {payload['record_count']}")
        print("  by type       : " + ", ".join(f"{k} {n}" for k, n in by_type.items()))
        print(f"  missing       : {contract['missing_handling']}")
        print(f"  capture       : {payload['capture_health']['status']}")
        print(f"  capture gaps  : {payload['capture_health']['counts']['needs_reconcile']}")
    return 0


def _land_learning_tree(root: str, path: str, base_sha: str, blob: str) -> str | None:
    """Graft ``blob`` at ``path`` onto ``base_sha``'s tree; return the new root tree.

    Walks the path's directories from the leaf upward, rewriting one tree object per
    level, so the result shares every object it did not have to change. No checkout
    and no index: the base branch is read as objects, which is the whole point — keel
    runs s0-s12 inside a worktree while the primary checkout holds the base branch,
    and any recipe that checks the base branch out there exits 128 (#1163).
    """
    parts = path.split("/")
    entry = capture.TreeEntry(capture.TREE_MODE_BLOB, "blob", blob, parts[-1])
    for depth in range(len(parts) - 1, 0, -1):
        directory = "/".join(parts[:depth])
        # `None` here is the ordinary first lesson: that directory does not exist on
        # the base branch yet, so the level is composed from nothing rather than failing.
        listing = git.ls_tree(f"{base_sha}:{directory}", cwd=root)
        tree = git.mktree(capture.upsert_tree_entry(listing, entry), cwd=root)
        if tree is None:
            return None
        entry = capture.TreeEntry(capture.TREE_MODE_TREE, "tree", tree, parts[depth - 1])
    listing = git.ls_tree(base_sha, cwd=root)
    return git.mktree(capture.upsert_tree_entry(listing, entry), cwd=root)


def _contained_real_path(path: Path, root: str, sink: str) -> Path | None:
    """``path``'s **real** location when it is inside the sink's, else ``None``.

    Both ends are resolved, which does two jobs at once.

    It follows symlinks on the way in: `git hash-object` follows them too, and the one
    live safety check downstream counts *paths* in the finished commit, never where
    their bytes came from — so a link named `.keel/learning/x.md` passed every test this
    command made and published whatever it pointed at to the shared base branch under an
    innocent name.

    And it returns an **absolute** path for git to hash. A relative one is resolved
    against the process directory here and against ``cwd=root`` again inside git, so
    ``--root wt`` from the directory above applied the root twice and hashed nothing.

    Containment is against the **sink**, not the checkout. Inside the repository is the
    wrong boundary here for the same reason it was wrong for the recorded path: an
    untracked `.env` beside the code is in the repository, and a link to it from inside
    the sink satisfied a checkout-wide test. When the sink's own real path cannot be
    resolved — it is a template component away from existing — nothing can be judged
    against it, and the landing refuses rather than falling back to the wider boundary.
    """
    # No `sink is None` guard: a plan that reached the landing has a sink, because
    # `learning_land_plan` refuses one it could not resolve — a branch no input can take
    # is a claim about the data the tests cannot check.
    try:
        real, base = path.resolve(), Path(root).resolve()
    except OSError:  # pragma: no cover - an unstattable path fails closed as uncontained
        return None
    if not real.is_relative_to(base):
        return None
    # **The same rule the plan applied, on the resolved path.** Resolving the sink to a
    # directory instead looked equivalent and was not: `.keel/{date}/learning` is a
    # template, so it names no directory on disk, and every project with a placeholder in
    # its sink was `planned` by the pure layer and then refused here on every run.
    # `path_under_sink` compares literal components, and the plan has already refused a
    # sink it could not resolve — so the two layers are one answer rather than two that
    # agree only sometimes.
    relative = real.relative_to(base).as_posix()
    return real if capture.path_under_sink(relative, sink) else None


def _land_learning_attempt(args, plan: dict, *, expect_head: str | None = None) -> dict:
    """One build-and-push attempt. Returns ``{"status", "detail", "commit", "base"}``.

    ``status`` is ``landed``, ``already-landed``, ``contended`` (another ship pushed
    first - the caller retries) or ``failed``. ``expect_head`` is the commit the target
    branch must be at — the pull request head ``--write`` rendered the lesson for; anything
    else is ``failed``.
    """
    root, path, remote = args.root, plan["path"], plan["remote"]
    # **Checked, because the ref resolves either way.** s11 runs after s10 moved
    # `<remote>/<base>`, and a failed fetch leaves the remote-tracking ref at the
    # pre-merge tip — so the commit is built as a *sibling* of the merge, the push is a
    # non-fast-forward, and that is genuine contention by every test we have. It is
    # retried, the fetch fails the same way, and the budget is spent on a race with
    # nobody. A fetch that could not run is the answer, not the symptom it produces.
    # The branch the commit goes **to**, which is the pull request's own under #1203 —
    # fetching the base instead would build the lesson on a remote-tracking ref that
    # names the wrong branch entirely, or a stale copy of the right one.
    target = plan.get("onto") or plan["base_branch"]
    # **A configured remote, or nothing.** git reads an unconfigured name as a path, so with
    # no remote called `origin` the fetch below read a directory of that name in the
    # checkout — and the push ran that repository's hooks (#1223).
    if git.remote_url(remote, cwd=root) is None:
        return _land_result("failed", f"no remote named {remote!r} is configured", None, None)
    fetched = git.fetch(remote, target, cwd=root)
    if not fetched.ok:
        return _land_result(
            "failed",
            f"cannot fetch {remote}/{target}: {fetched.output.strip()}",
            None,
            None,
        )
    # The exact ref the fetch just wrote: `rev-parse` falls back through `refs/tags/` and
    # `refs/heads/` for a full name that is missing, `show-ref --verify` does not (#1223).
    base_sha = git.resolve_ref(plan["remote_ref"], cwd=root)
    if base_sha is None:
        return _land_result("failed", f"cannot resolve {plan['remote_ref']}", None, None)
    # **The pull request's head, or nothing is built.** `--onto` names a branch, and a
    # branch is only a name: the lesson reports the gates-pass recorded for one head, and
    # the head-pin exemption covers a landing on top of *that* commit. A tip that is
    # anything else — a push since, or a commit that reached the ref some other way — was
    # not what anyone checked, and building on it would push it along with the lesson.
    if expect_head is not None and base_sha != expect_head:
        return _land_result(
            "failed",
            f"{plan['remote_ref']} is at {base_sha}, not at {expect_head}, the head of pull "
            f"request #{args.pr}; nothing was pushed",
            None,
            base_sha,
        )
    # `_recorded_artifact`, not `os.path.join(root, path)`: the join resolved against
    # the *process* directory for `isfile` and then again against `root` inside git,
    # so a relative root that is not `.` was applied twice. The repo fixed this exact
    # bug once already, sixty lines away, and the comment there says so.
    resolved = _recorded_artifact(path, root)
    if resolved is None:
        # **Gone locally because a landing already took it.** A successful landing removes
        # the now-redundant working-tree copy, so a resumed or retried s11 finds no file —
        # and reporting `failed` there would break the re-run guarantee the command makes.
        # The path already on the target branch is the answer: the lesson is where it
        # belongs. Only a path that is neither here nor there is a missing artifact.
        if git.rev_parse(f"{base_sha}:{path}", cwd=root) is not None:
            return _land_result(
                "already-landed",
                f"{path} is already on {plan['remote_ref']}; the local copy was removed "
                "by the landing that put it there",
                None,
                base_sha,
            )
        return _land_result(
            "failed", f"no such capture artifact: {_resolve_under_root(path, root)}", None, base_sha
        )
    # **Where the content came from, not only where the path points.** The safety check
    # below counts *paths* in the finished commit, so a path inside the sink whose file
    # is a symlink out of the checkout passed it while publishing someone else's file to
    # the base branch — `git hash-object` follows the link. Resolving both ends and
    # comparing them is the containment the docstrings already claim.
    real = _contained_real_path(resolved, root, plan.get("sink"))
    if real is None:
        return _land_result(
            "failed",
            f"refusing to hash {path}: it resolves outside the learning sink ({resolved})",
            None,
            base_sha,
        )
    blob = git.hash_object(str(real), cwd=root)
    if blob is None:
        return _land_result("failed", f"cannot hash {real}", None, base_sha)
    # **Asked before building, so a re-run is a no-op rather than an empty commit.**
    # The s11 recipe is allowed to run twice (a resumed run, a retried session), and a
    # landing that pushed a parentless-looking no-change commit each time would add a
    # commit to the base branch for every retry.
    if git.rev_parse(f"{base_sha}:{path}", cwd=root) == blob:
        return _land_result(
            "already-landed", f"{path} is already on {plan['remote_ref']}", None, base_sha
        )
    tree = _land_learning_tree(root, path, base_sha, blob)
    if tree is None:
        return _land_result("failed", f"cannot build a tree carrying {path}", None, base_sha)
    commit = git.commit_tree(tree, parent=base_sha, message=plan["message"], cwd=root)
    if commit is None:
        return _land_result("failed", "cannot create the landing commit", None, base_sha)
    # **The one live safety check.** Everything above composes trees from the base
    # branch's own objects, so a composition bug is the only way this commit could
    # carry something else - and the branch it would carry it to is the shared base.
    # An unreadable diff fails closed: this must never push what it could not check.
    touched = git.diff_names(base_sha, commit, cwd=root)
    if touched != [path]:
        return _land_result(
            "failed",
            f"refusing to push: the landing commit changes {touched}, not [{path!r}]",
            commit,
            base_sha,
        )
    pushed = git.push_commit(remote, commit, plan["ref"], cwd=root)
    if pushed.ok:
        return _land_result("landed", f"{path} landed on {plan['remote_ref']}", commit, base_sha)
    detail = pushed.output.strip()
    if capture.push_rejection_is_contention(detail):
        return _land_result("contended", detail, commit, base_sha)
    return _land_result("failed", detail, commit, base_sha)


def _drop_landed_copy(root: str, path: str, landed: str | None) -> str:
    """Remove the working-tree copy of a lesson now committed, when it is the same bytes.

    **git will not pull over an untracked file, even one byte-identical to the file
    arriving.** Measured: the writer puts the lesson in the checkout untracked, the landing
    puts the same path on the branch, and the next `git pull` there aborts with *untracked
    working tree files would be overwritten by merge* — until someone deletes a file keel
    wrote. The landing is what made that copy redundant, so the landing removes it.

    Only when it is provably redundant: the blob in the working tree must equal the blob
    at that path in ``landed``. A lesson someone edited after it was written is kept, and
    so is anything that cannot be read. Returns ``removed``, ``kept`` or ``absent``.

    **Never a tracked file.** After the merge a `git pull` puts the lesson in the index, and
    a re-run that finds it already landed would otherwise delete a file the checkout tracks
    — same bytes, so every check above passes. ``:<path>`` asks the index literally, with no
    pathspec globbing; measured on a tracked ``x*.md`` beside an untracked ``xy.md``.
    """
    local = _recorded_artifact(path, root)
    if local is None:
        return "absent"
    committed = git.rev_parse(f"{landed}:{path}", cwd=root) if landed else None
    current = git.hash_object(str(local.resolve()), cwd=root)
    if committed is None or current != committed:
        return "kept"
    return _unlink_untracked(local, path, root)


def _discard_unlanded_lesson(root: str, path: str) -> str:
    """Remove the lesson ``--write`` wrote when it did not land: ``removed``, ``kept``, ``absent``.

    A lesson that is not on the pull request is not durable, and left untracked in the
    primary checkout it is the orphan #1203 exists to end — no record will name it, and a
    later landing at the same path meets it in `git pull`. Re-running s10 writes it again.
    """
    local = _recorded_artifact(path, root)
    if local is None:
        return "absent"
    return _unlink_untracked(local, path, root)


def _unlink_untracked(local: Path, path: str, root: str) -> str:
    """Delete ``local`` unless the checkout tracks ``path``; ``removed`` or ``kept``."""
    if git.rev_parse(f":{path}", cwd=root) is not None:
        return "kept"
    try:
        local.unlink()
    except OSError:  # pragma: no cover - a file that vanished or is read-only stays as-is
        return "kept"
    return "removed"


#: Landing outcomes that are not failures: the lesson is on the branch, or there was nothing
#: to put there. `failed` is the one that is — and s10 still merges past it (fail-soft).
_LAND_OK_STATUSES = (
    "landed",
    "already-landed",
    "not-required",
    "no-artifact",
    "would-land",
)


def _land_result(status: str, detail: str, commit: str | None, base: str | None) -> dict:
    return {"status": status, "detail": detail, "commit": commit, "base": base}


def _lesson_write(
    status: str,
    path: str | None,
    detail: str,
    commit: str | None = None,
    head: str | None = None,
) -> dict:
    """``head`` is the pull request head a ``written`` lesson was rendered for."""
    return {"status": status, "path": path, "detail": detail, "commit": commit, "head": head}


def _land_write_refusal(args: argparse.Namespace) -> str | None:
    """Why ``capture-land --write`` cannot run as invoked, or ``None``."""
    if args.pr is None:
        return "--write needs --pr: the lesson is written from that pull request"
    if args.artifact is not None:
        return "--write and --artifact are exclusive: --write lands the lesson it writes"
    if args.dry_run:
        return "--write and --dry-run are exclusive: a dry run writes no lesson to land"
    return None


def _write_lesson_to_land(args: argparse.Namespace, config: cfg.ProjectConfig, records) -> dict:
    """Write the lesson ``capture-land --write`` lands, or say why there is none (#1203).

    s10 used to write it with ``keel ship --live --append-ledger``, and that is a ship-run
    recorder: it appends a ledger row stamped with the pull request's head, capture marker
    included, and a later row for the same (PR, head) is dropped — so a merge that then
    failed could not be recorded as anything but the ``applied`` that row already claimed.
    This writes the document and nothing else. The capture is recorded at s11, after the
    merge, by the append that names this path.

    The facts are the ones that append will carry, read the same way: the issue through
    :func:`_capture_issue_facts`, the files through :func:`_capture_changed_files`, and the
    writer handed a ``ship`` namespace parsed from the flags s11 passes. The gate words are
    the gates-pass recorded for the head — s10 runs no gates, and a lesson that reported
    none would be wrong about the one fact the merge rests on.

    **One lesson per pull request.** A retried s10 — the merge window closed, and the run
    resumes tomorrow — must not write a second document under tomorrow's date, so a lesson
    a landing already put on this pull request, and that the pull request still carries, is
    reported ``already-landed`` and nothing is written.

    Returns ``{"status", "path", "detail", "commit"}``: ``written`` (a new document at
    ``path``, to land), ``already-landed`` (``commit`` put ``path`` on the pull request),
    ``no-artifact`` (the policy writes no document, or this one duplicates a lesson already
    durable — the s11 append then records that one, as it always has), or ``failed``.
    """
    pr = args.pr
    try:
        owner_repo = _owner_repo(config)
        pull = _gh_json(["repos", owner_repo, "pulls", str(pr)], cwd=args.root)
    except ValueError as exc:
        return _lesson_write("failed", None, f"cannot read pull request #{pr}: {exc}")
    head = pull.get("head") if isinstance(pull.get("head"), dict) else {}
    head_sha = head.get("sha") if isinstance(head.get("sha"), str) else None
    if not head_sha:
        return _lesson_write("failed", None, f"pull request #{pr} reports no head commit")
    files = github.pr_files(pr, cwd=args.root)
    if files is None:
        return _lesson_write("failed", None, f"cannot read the files pull request #{pr} changed")
    try:
        landed = _landed_lesson(config, owner_repo, pr, files, cwd=args.root)
    except ValueError as exc:
        return _lesson_write("failed", None, f"cannot read pull request #{pr}'s commits: {exc}")
    if landed is not None:
        return _lesson_write(
            "already-landed",
            landed["path"],
            f"{landed['path']} already rides pull request #{pr} (landed by {landed['sha']}); "
            "no second lesson is written",
            landed["sha"],
        )
    passed, record = ledger.gates_pass_for_head(records, pr, head_sha)
    if not passed:
        return _lesson_write(
            "failed",
            None,
            f"no gates-pass is recorded for {head_sha} under {args.root}; the lesson reports "
            "the gates that passed on the head it merges with, so they must have run",
        )
    flags = [
        "ship",
        args.path,
        f"--root={args.root}",
        "--live",
        "--append-ledger",
        "--capture-status=applied",
        f"--pull-request={pr}",
        f"--head-sha={head_sha}",
    ]
    if args.issue is not None:
        flags.append(f"--issue={args.issue}")
    ship_args = build_parser().parse_args(flags)
    result = _write_learning_sink(
        ship_args,
        config,
        _capture_changed_files(ship_args, config, files),
        records,
        _recorded_gate_outcomes(record),
        _capture_issue_facts(ship_args),
    )
    if result is None:
        return _lesson_write("no-artifact", None, "the capture policy writes no document here")
    if not result["ok"]:
        return _lesson_write("failed", None, f"cannot write the lesson: {result['error']}")
    if result["reused"]:
        return _lesson_write(
            "no-artifact",
            None,
            f"this lesson duplicates {result['path']}, which is already durable; "
            "the s11 append records that one",
        )
    return _lesson_write("written", result["path"], f"wrote {result['path']}", head=head_sha)


def _recorded_gate_outcomes(record: dict) -> list[GateOutcome]:
    """A gates-pass record's gates, as the outcomes the learning writer words them from.

    Only what :func:`_gate_word` reads is restored. The record keeps a finding *count*, not
    the findings, and no lesson sentence needs them. Called only on a record
    :func:`keel.ledger.record_gates_passed` accepted, which is what makes ``gates`` a
    non-empty list of mappings here.
    """
    return [
        GateOutcome(
            gate=str(item.get("gate")),
            ok=item.get("ok") is True,
            skipped=item.get("skipped") is True,
            not_run=item.get("not_run") is True,
        )
        for item in record["gates"]
    ]


def _landed_lesson(
    config: cfg.ProjectConfig,
    owner_repo: str,
    pr_number: int,
    pr_files: list[str],
    *,
    cwd: str,
) -> dict[str, str] | None:
    """The lesson a landing already put on this pull request, newest first; ``None`` if none.

    A commit counts when :func:`keel.capture.capture_only_descent` accepts it against its
    own parent — the marker, one parent, one added or modified path inside the sink: the
    test the head-pin exemption applies, so a stray commit that merely *says* it is a
    landing is not one. And its path must still be among the files the pull request
    changes; a lesson a later commit deleted is not riding it any more.

    The commits are read from the pull request, not walked back from its head, on purpose:
    a fix pushed after the landing leaves the lesson below the tip, and it is still this
    pull request's lesson. Only commits carrying the marker are fetched, and at most
    ``_COVERED_HEADS_LIMIT`` of them.
    """
    sink = capture.land_sink_root(config, pr_number=pr_number, base_branch=config.base_branch or "")
    carried = set(pr_files)
    commits = _gh_json_list(["repos", owner_repo, "pulls", str(pr_number), "commits"], cwd=cwd)
    marked = [
        item["sha"]
        for item in reversed(commits)
        if isinstance(item.get("sha"), str)
        and isinstance(item.get("commit"), dict)
        and capture.carries_landing_marker(item["commit"].get("message"))
    ]
    for sha in marked[:_COVERED_HEADS_LIMIT]:
        facts = _commit_facts(owner_repo, sha, cwd=cwd)
        parents = facts.get("parents") if facts else None
        if not isinstance(parents, list) or len(parents) != 1:
            continue
        if not capture.capture_only_descent(parents[0], sha, [facts], sink=sink):
            continue
        if facts["files"][0] in carried:
            return {"sha": sha, "path": facts["files"][0]}
    return None


def _cmd_capture_land(args: argparse.Namespace) -> int:
    """Land one run's learning document on a branch (#1163, #1203).

    With ``--write --onto`` — which is how `/keel:ship` runs it, at s10 before the evidence
    gate — it writes the lesson itself (:func:`_write_lesson_to_land`) and lands it on the
    pull request's own branch, so the lesson merges with the work it describes and
    base-branch protection never sees the push. Without ``--write`` the artifact is
    ``--artifact``, or the one the pull request's latest ``ship_run`` record names; without
    ``--onto`` the branch is ``<remote>/<base_branch>``, which a base that requires pull
    requests refuses.

    This is **not** a merge path and does not touch one. It pushes a single commit carrying
    a single file; `keel merge` at s10 remains the only way a pull request reaches the base.
    Nor does it write the run ledger: the capture is recorded at s11, after the merge.
    """
    try:
        config = cfg.load_config(args.path)
    except FileNotFoundError:
        print(f"no such config: {args.path}", file=sys.stderr)
        return 1
    except cfg.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    config = _effective_base_config(config, args.pr, args.root)

    refusal = _land_write_refusal(args) if args.write else None
    if refusal is not None:
        print(refusal, file=sys.stderr)
        return 1

    artifact = args.artifact
    written: dict | None = None
    ledger_path = ledger.resolve_path(args.root, config)
    if args.write or (artifact is None and args.pr is not None):
        try:
            records = ledger.read_records(ledger_path, warn=_ledger_warning)
        except ledger.LedgerError as exc:
            print(f"invalid ledger {ledger_path}: {exc}", file=sys.stderr)
            return 1
        if args.write:
            # Asked of the plan before anything is read or written: a sink outside the
            # checkout (`not-required` — s11 writes that one, as before) or a remote or
            # branch git cannot take (`failed`) must not cost a lesson on disk.
            precheck = capture.learning_land_plan(
                config, artifact=None, remote=args.remote, onto=args.onto
            )
            written = (
                _write_lesson_to_land(args, config, records)
                if precheck["status"] == "no-artifact"
                else _lesson_write(precheck["status"], None, precheck["reason"])
            )
            artifact = written["path"]
        else:
            record = ledger.latest_ship_run_for_pr(records, args.pr)
            capture_block = record.get("capture") if isinstance(record, dict) else None
            if isinstance(capture_block, dict):
                artifact = capture_block.get("artifact")

    plan = capture.learning_land_plan(
        config,
        artifact=artifact,
        pr_number=args.pr,
        issue_number=args.issue,
        remote=args.remote,
        onto=args.onto,
        attempts=args.attempts,
    )
    attempts: list[dict] = []
    outcome = {"status": plan["status"], "detail": plan["reason"], "commit": None, "base": None}
    if (
        written is not None
        and written["status"] != "written"
        and plan["status"] in ("planned", "no-artifact")
    ):
        # The write already settled it: a lesson on the pull request, nothing to write, or
        # a failure to read or write. A plan that refuses outright keeps its own answer.
        outcome = _land_result(written["status"], written["detail"], written["commit"], None)
    elif plan["status"] == "planned":
        if args.dry_run:
            outcome = _land_result("would-land", plan["reason"], None, None)
        else:
            # `--write --onto` rendered the lesson for the head it read, so the branch must
            # still be at that head. Without `--onto` the target is the base branch, which
            # is never a pull request's head; without `--write` no head was read. Asked of
            # the flag, not the plan: `plan["onto"]` names the destination either way, the
            # base branch included, so reading it pinned every base landing to the PR head.
            expect_head = written["head"] if written is not None and args.onto else None
            for _ in range(plan["attempts"]):
                outcome = _land_learning_attempt(args, plan, expect_head=expect_head)
                attempts.append(outcome)
                if outcome["status"] != "contended":
                    break
            else:
                # The last attempt's own detail is kept. Substituting a generic sentence
                # here is what let three refusals be reported as a branch that "moved",
                # printing a cause that had not happened over the server's actual reason.
                last = attempts[-1]
                outcome = _land_result(
                    "failed",
                    f"{plan['remote_ref']} moved under every one of "
                    f"{plan['attempts']} attempt(s); the lesson was not landed. "
                    f"Last push said: {last['detail']}",
                    last["commit"],
                    last["base"],
                )

    local_copy = None
    if outcome["status"] == "landed":
        local_copy = _drop_landed_copy(args.root, plan["path"], outcome["commit"])
    elif outcome["status"] == "already-landed":
        local_copy = _drop_landed_copy(
            args.root, plan["path"], outcome["commit"] or outcome["base"]
        )
    elif written is not None and written["status"] == "written":
        local_copy = _discard_unlanded_lesson(args.root, written["path"])
    payload = {
        "schema_version": capture.LEARNING_LAND_SCHEMA_VERSION,
        "plan": plan,
        "status": outcome["status"],
        "detail": outcome["detail"],
        "commit": outcome["commit"],
        "base": outcome["base"],
        "attempts": attempts,
        "local_copy": local_copy,
        "write": written,
    }
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"keel capture-land — {outcome['status']}  {outcome['detail']}")
        if outcome["commit"] and outcome["status"] == "landed":
            print(f"  commit  : {outcome['commit']}")
    # `not-required` and `no-artifact` are answers, not failures: a project whose sink
    # lives outside the checkout, and a run that captured nothing, both did the right
    # thing and must not fail an s11 that has already merged.
    return 0 if outcome["status"] in _LAND_OK_STATUSES else 1


def _cmd_capture_verify(args: argparse.Namespace) -> int:
    try:
        config = cfg.load_config(args.path)
    except FileNotFoundError:
        print(f"no such config: {args.path}", file=sys.stderr)
        return 1
    except cfg.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    ledger_path = ledger.resolve_path(args.root, config)
    try:
        records = ledger.read_records(ledger_path, warn=_ledger_warning)
    except ledger.LedgerError as exc:
        print(f"invalid ledger {ledger_path}: {exc}", file=sys.stderr)
        return 1
    try:
        derived_prs, derivation = _capture_verify_merged_prs(args, config)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    report = capture.verify_session(records, derived_prs)

    reconcile_active = derivation["source"] != "args" or _reconcile_inputs_active(args)
    reconcile_report = None
    if reconcile_active:
        verdict_counts = _capture_verify_verdict_counts(args, config, derived_prs)
        reconcile_report = captureverify.reconcile(
            records, derived_prs, verdict_counts=verdict_counts
        )

    payload = {
        "contract": capture.contract_as_dict(config),
        "ledger_path": str(ledger_path),
        "merged_pr_source": derivation,
        "verification": report,
    }
    if reconcile_report is not None:
        payload["reconcile"] = reconcile_report

    base_ok = report["status"] == "complete"
    reconcile_ok = reconcile_report is None or reconcile_report["ok"]
    # A failed transport empties the *derived* merged-PR set, so the union degenerates to
    # exactly the list the agent supplied — and the anti-shrink defence this command
    # exists to provide silently evaporates, taking any un-captured PR with it. An audit
    # that could not observe must say "cannot certify", never "clean" (#630).
    transport_failed = derivation.get("transport_failed") is True
    status = "transport-unavailable" if transport_failed else report["status"]
    payload["status"] = status
    payload["certified"] = base_ok and reconcile_ok and not transport_failed

    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"keel capture-verify — {status}  {ledger_path}")
        print(f"  merged-PR source: {derivation['source']} ({len(derived_prs)} PR(s))")
        if transport_failed:
            print(
                "  transport     : FAILED — the derived merged-PR set is unobservable, "
                "so this audit cannot certify that every merged PR was captured"
            )
        for result in report["results"]:
            state = "ok" if result["ok"] else "FAIL"
            print(
                f"  {state:>4}  PR #{result['pr']}  {result['status']}  {result['reason'] or '-'}"
            )
        if reconcile_report is not None:
            for finding in reconcile_report["findings"]:
                print(
                    f"  FAIL  reconcile PR #{finding['pr']}  {finding['type']}  {finding['reason']}"
                )
            # Notes are not failures, and a note nobody sees is not a report: without
            # this loop `applied-elsewhere` existed only in `--json`, which is not the
            # command operators read.
            for note in reconcile_report.get("notes", ()):
                print(f"  note  reconcile PR #{note['pr']}  {note['type']}  {note['message']}")
            if reconcile_report["ok"]:
                print("  reconcile: ok")
    return 0 if payload["certified"] else 1


def _cmd_consent_verify(args: argparse.Namespace) -> int:
    try:
        config = cfg.load_config(args.path)
    except FileNotFoundError:
        print(f"no such config: {args.path}", file=sys.stderr)
        return 1
    except cfg.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        records = _consent_ledger_records(args, config)
    except ledger.LedgerError as exc:
        print(f"invalid run ledger: {exc}", file=sys.stderr)
        return 1
    try:
        observed = _consent_observed_effects(args, config)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    found = consentverify.consent_for_pr(records, args.pr, head_sha=observed.head_sha)
    has_record = found["has_record"]
    report = consentverify.reconcile(observed, found["scopes"], has_consent_record=has_record)
    payload = {
        "schema_version": consentverify.SCHEMA_VERSION,
        "pull_request": args.pr,
        "consent_source": found["source"],
        "delegation": found["delegation"],
        "delegation_refused": found["delegation_refused"],
        "scope_effect_table": consentverify.scope_effect_table(),
        "reconcile": report,
    }
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"keel consent-verify — {report['verdict']}  PR #{args.pr}")
        print(f"  consent record : {'present' if has_record else 'absent (advisory)'}")
        if (delegated := found["delegation"]) is not None:
            print(
                f"  delegated by   : {delegated['operator']} ({delegated['source']}, "
                f"{delegated['delegated_at']}) to swarm {delegated['swarm_id']} "
                f"cluster {delegated['cluster']} at {delegated['pushed_head']}"
            )
        if found["delegation_refused"] is not None:
            print(f"  delegation     : not applied — {found['delegation_refused']}")
        print(f"  approved scopes: {', '.join(report['approved_scopes']) or 'none'}")
        print(f"  observed       : {', '.join(report['observed_effects']) or 'none'}")
        for finding in report["uncovered"]:
            print(f"  FAIL  {finding['message']}")
        if report["verdict"] == consentverify.VERDICT_PASS:
            print("  all observed mutations covered by approved scopes")
    return 0 if report["ok"] else 1


def _consent_ledger_records(
    args: argparse.Namespace,
    config: cfg.ProjectConfig,
) -> list[dict[str, Any]]:
    """The run ledger's ship runs and consent delegations, for consent-verify.

    Reads the offline fixture given by ``--ledger-jsonl``, or the configured path under
    ``--root``. :func:`keel.consentverify.consent_for_pr` picks the PR's consent from
    them: its ship run's, else the consent a live swarm run delegated to it (#1400).
    """
    fixture = getattr(args, "ledger_jsonl", None)
    kinds = consentverify.LEDGER_KINDS
    if fixture is not None:
        return ledger.parse_records(
            Path(fixture).read_text(encoding="utf-8"), warn=_ledger_warning, kinds=kinds
        )
    return ledger.read_records(
        ledger.resolve_path(args.root, config), warn=_ledger_warning, kinds=kinds
    )


def _consent_observed_effects(
    args: argparse.Namespace,
    config: cfg.ProjectConfig,
) -> consentverify.ObservedEffects:
    """Observe the mutating side effects on the PR for consent reconciliation.

    Offline (``--offline``): the effect flags are taken straight from the
    ``--pr-exists``/``--commented``/``--merged``/``--labeled`` switches, so tests
    are deterministic with no transport. Live: the PR state is read via the thin
    ``gh`` wrappers, fail-soft — a transport failure raises so the operator sees
    the fetch error rather than a silently-empty observation.
    """
    if args.offline:
        return consentverify.ObservedEffects(
            pr_exists=args.pr_exists,
            commented=args.commented,
            merged=args.merged,
            labeled=args.labeled,
            head_sha=args.head_sha,
        )
    owner_repo = _owner_repo(config)
    pr = _gh_json(["repos", owner_repo, "pulls", str(args.pr)], cwd=args.root)
    comments = _gh_json_list(
        ["repos", owner_repo, "issues", str(args.pr), "comments"], cwd=args.root
    )
    return consentverify.ObservedEffects(
        pr_exists=True,
        commented=bool(comments),
        merged=pr.get("merged") is True,
        labeled=bool(_label_names(pr.get("labels"))),
        head_sha=_head_sha(pr.get("head")),
    )


def _head_sha(head: Any) -> str | None:
    """The commit a REST pull request's ``head`` object points at, or ``None``."""
    sha = head.get("sha") if isinstance(head, dict) else None
    return sha if isinstance(sha, str) and sha.strip() else None


def _cmd_close_reconcile(args: argparse.Namespace) -> int:
    try:
        config = cfg.load_config(args.path)
    except FileNotFoundError:
        print(f"no such config: {args.path}", file=sys.stderr)
        return 1
    except cfg.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    done_label = _done_label(config)
    try:
        records = _close_ledger_records(args, config)
    except ledger.LedgerError as exc:
        print(f"invalid run ledger: {exc}", file=sys.stderr)
        return 1
    try:
        observed = _close_observed_issues(args, config, records, done_label)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    report = closeorder.reconcile(observed, done_label=done_label)
    payload = {
        "schema_version": closeorder.SCHEMA_VERSION,
        "done_label": done_label,
        "reconcile": report,
    }
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        observed_count = report["summary"]["observed"]
        print(f"keel close-reconcile — {report['verdict']}  ({observed_count} issue(s))")
        for finding in report["findings"]:
            print(f"  FLAG  {finding['message']}")
        if report["ok"]:
            print("  all observed issues consistent with the ledger")
    return 0 if report["ok"] else 1


def _done_label(config: cfg.ProjectConfig) -> str:
    """Resolve the done-marking label from ``policy_pack.status_transitions.done``.

    Falls back to :data:`keel.closeorder.DEFAULT_DONE_LABEL` when a project does
    not configure a done transition, so the reconcile still has a label to check.
    """
    policy = config.policy_pack if isinstance(config.policy_pack, dict) else {}
    transitions = policy.get("status_transitions")
    done = transitions.get("done") if isinstance(transitions, dict) else None
    return done if isinstance(done, str) and done.strip() else closeorder.DEFAULT_DONE_LABEL


def _close_ledger_records(
    args: argparse.Namespace,
    config: cfg.ProjectConfig,
) -> list[dict[str, object]]:
    """Load the ship_run ledger records for close-ordering reconciliation.

    Reads the run ledger (offline fixture via ``--ledger-jsonl`` or the configured
    path under ``--root``) and returns every record; the per-issue lookup is done
    by :func:`keel.closeorder.latest_record_for_issue`.
    """
    fixture = getattr(args, "ledger_jsonl", None)
    if fixture is not None:
        return ledger.parse_records(Path(fixture).read_text(encoding="utf-8"), warn=_ledger_warning)
    return ledger.read_records(ledger.resolve_path(args.root, config), warn=_ledger_warning)


def _close_observed_issues(
    args: argparse.Namespace,
    config: cfg.ProjectConfig,
    records: list[dict[str, object]],
    done_label: str,
) -> list[closeorder.ObservedIssue]:
    """Observe each issue's lifecycle state for close-ordering reconciliation.

    Offline (``--offline``): the ``--closed``/``--status-done`` switches apply to
    every ``--issue`` so tests are deterministic with no transport. Live: each
    issue's state and labels are read via ``gh``; a transport failure raises so
    the operator sees the fetch error rather than a silently-empty observation.
    """
    observed: list[closeorder.ObservedIssue] = []
    for number in args.issue:
        record = closeorder.latest_record_for_issue(records, number)
        if args.offline:
            labels = (done_label,) if args.status_done else ()
            observed.append(
                closeorder.ObservedIssue(
                    number=number,
                    closed=args.closed,
                    labels=labels,
                    record=record,
                )
            )
            continue
        owner_repo = _owner_repo(config)
        issue = _gh_json(["repos", owner_repo, "issues", str(number)], cwd=args.root)
        observed.append(
            closeorder.ObservedIssue(
                number=number,
                closed=issue.get("state") == "closed",
                labels=tuple(_label_names(issue.get("labels"))),
                record=record,
            )
        )
    return observed


def _cmd_dryrun_verify(args: argparse.Namespace) -> int:
    try:
        config = cfg.load_config(args.path)
    except FileNotFoundError:
        print(f"no such config: {args.path}", file=sys.stderr)
        return 1
    except cfg.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        before = _dryrun_snapshot_from_json(args.before_json)
    except (OSError, ValueError) as exc:
        print(f"invalid before snapshot: {exc}", file=sys.stderr)
        return 1
    try:
        after = _dryrun_after_snapshot(args, config)
    except (OSError, ValueError, ledger.LedgerError) as exc:
        print(f"invalid after snapshot: {exc}", file=sys.stderr)
        return 1

    report = dryrunverify.reconcile(before, after, run_id=args.run_id, issue=args.issue)
    payload = {"schema_version": dryrunverify.SCHEMA_VERSION, "reconcile": report}
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"keel dryrun-verify — {report['verdict']}  run {args.run_id!r} issue #{args.issue}")
        for finding in report["findings"]:
            print(f"  LEAK  {finding['message']}")
        if report["ok"]:
            print("  dry run left no new ledger record, branch, or PR")
    return 0 if report["ok"] else 1


def _dryrun_snapshot_from_json(path: str) -> dryrunverify.ArtifactSnapshot:
    """Parse an artifact snapshot from a JSON file ``{ledger_run_ids, branches, pr_numbers}``."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("snapshot must be a JSON object")
    return dryrunverify.ArtifactSnapshot(
        ledger_run_ids=tuple(str(rid) for rid in data.get("ledger_run_ids", ())),
        branches=tuple(str(name) for name in data.get("branches", ())),
        pr_numbers=tuple(int(num) for num in data.get("pr_numbers", ())),
    )


def _dryrun_after_snapshot(
    args: argparse.Namespace,
    config: cfg.ProjectConfig,
) -> dryrunverify.ArtifactSnapshot:
    """Gather the post-dry-run artifact snapshot.

    Offline (``--after-json``): the snapshot is read straight from the fixture so
    tests are deterministic. Live: ledger run_ids come from the configured ledger,
    branches from ``git for-each-ref``, and PRs from ``gh pr list`` scoped to the
    run's issue ship-branch pattern.

    The after snapshot is read **fail-closed**: a corrupt ledger, a failed
    ``git``/``gh`` read, all raise. An integrity detector that cannot observe the
    after state must say "cannot certify", never silently report a clean diff —
    an empty-on-error snapshot would mask a real leak (``after − before = ∅``).
    """
    if args.after_json is not None:
        return _dryrun_snapshot_from_json(args.after_json)
    records = ledger.read_records(ledger.resolve_path(args.root, config), warn=_ledger_warning)
    run_ids = tuple(
        str(record["run_id"])
        for record in records
        if record.get("record_type") == ledger.RECORD_TYPE_SHIP_RUN
        and isinstance(record.get("run_id"), str)
    )
    branches_result = git.list_branches(cwd=args.root)
    if not branches_result.ok:
        raise ValueError(
            "after snapshot incomplete: git branch listing failed; cannot certify dry run"
        )
    branches = tuple(line.strip() for line in branches_result.stdout.splitlines() if line.strip())
    pattern = dryrunverify.issue_branch_pattern(args.issue)
    pr_numbers = tuple(
        number for number, head in _dryrun_live_prs(args.root) if pattern.search(head)
    )
    return dryrunverify.ArtifactSnapshot(
        ledger_run_ids=run_ids,
        branches=branches,
        pr_numbers=pr_numbers,
    )


def _dryrun_live_prs(root: str) -> list[tuple[int, str]]:
    """Return ``(number, headRefName)`` for the repo's PRs.

    Fail-closed: a ``gh`` transport failure raises ``ValueError`` rather than
    degrading to an empty list, so an unobservable PR set can never masquerade
    as "no new PRs" and hide a leaked PR. Malformed entries are skipped (a
    well-formed-but-empty list is a legitimate observation).
    """
    result = github.list_prs(cwd=root)
    if not result.ok:
        raise ValueError("after snapshot incomplete: gh PR listing failed; cannot certify dry run")
    entries = json.loads(result.stdout or "[]")
    pairs: list[tuple[int, str]] = []
    for entry in entries if isinstance(entries, list) else ():
        if not isinstance(entry, dict):
            continue
        number = entry.get("number")
        head = entry.get("headRefName")
        if isinstance(number, int) and isinstance(head, str):
            pairs.append((number, head))
    return pairs


def _reconcile_inputs_active(args: argparse.Namespace) -> bool:
    return bool(
        getattr(args, "from_transport", False)
        or getattr(args, "merged_prs_json", None)
        or getattr(args, "verdict_count", None)
        or getattr(args, "pr_reviews_json", None)
    )


def _capture_verify_merged_prs(
    args: argparse.Namespace, config: cfg.ProjectConfig
) -> tuple[list[int], dict[str, object]]:
    """Resolve the authoritative merged-PR set for capture reconciliation.

    Priority: an explicit transport fixture (``--merged-prs-json``), then a live
    transport derivation (``--from-transport``), then the explicit ``--merged-pr``
    override. ``--merged-pr`` always augments the derived set so an agent cannot
    *shrink* the merged set by omitting PRs (the union is verified).
    """
    explicit = list(args.merged_pr or ())
    fixture = getattr(args, "merged_prs_json", None)
    if fixture is not None:
        derived = _merged_prs_from_json(fixture)
        merged = _dedupe_ints([*derived, *explicit])
        return merged, {"source": "transport-fixture", "transport_failed": False}
    if getattr(args, "from_transport", False):
        derived, failed = _merged_prs_from_transport(args)
        merged = _dedupe_ints([*derived, *explicit])
        if not merged:
            raise ValueError("no merged PRs derived from transport and none passed via --merged-pr")
        return merged, {"source": "transport", "transport_failed": failed}
    if not explicit:
        raise ValueError("provide --merged-pr or --from-transport")
    return _dedupe_ints(explicit), {"source": "args", "transport_failed": False}


def _merged_prs_from_json(path: str) -> list[int]:
    items = _read_json_list(path)
    numbers: list[int] = []
    for item in items:
        number = item.get("number")
        if isinstance(number, int) and number > 0:
            numbers.append(number)
    return numbers


def _merged_prs_from_transport(args: argparse.Namespace) -> tuple[list[int], bool]:
    search = getattr(args, "merged_since", None)
    search_arg = f"merged:>={search}" if search else None
    result = github.merged_prs(search=search_arg, cwd=args.root)
    if not result.ok:
        return [], True
    try:
        items = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        return [], True
    if not isinstance(items, list):
        return [], True
    numbers = [
        item["number"]
        for item in items
        if isinstance(item, dict) and isinstance(item.get("number"), int)
    ]
    return numbers, False


def _capture_verify_verdict_counts(
    args: argparse.Namespace, config: cfg.ProjectConfig, merged_prs: list[int]
) -> dict[int, int]:
    """Evidence-side review-verdict counts per PR for the reviewer cross-check.

    Offline: ``--verdict-count PR=N`` fixtures. Live: counts are read from the
    transport per PR via the shared evidence counter; a fetch failure simply
    omits that PR (the cross-check degrades to advisory rather than failing).
    """
    explicit = dict(getattr(args, "verdict_count", None) or ())
    if explicit:
        return explicit
    if not getattr(args, "from_transport", False):
        return {}
    try:
        owner_repo = _owner_repo(config)
    except ValueError:
        # No owner/repo configured: the reviewer cross-check degrades to advisory.
        return {}
    counts: dict[int, int] = {}
    for pr in merged_prs:
        try:
            pr_comments = _gh_json_list(
                ["repos", owner_repo, "issues", str(pr), "comments"], cwd=args.root
            )
            pr_reviews = _gh_json_list(
                ["repos", owner_repo, "pulls", str(pr), "reviews"], cwd=args.root
            )
        except ValueError:
            continue
        counts[pr] = evidence.count_review_verdicts(pr_comments, pr_reviews, enforced=False)
    return counts


def _cmd_capture_reconcile(args: argparse.Namespace) -> int:
    try:
        config = cfg.load_config(args.path)
    except FileNotFoundError:
        print(f"no such config: {args.path}", file=sys.stderr)
        return 1
    except cfg.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    ledger_path = ledger.resolve_path(args.root, config)
    try:
        records = ledger.read_records(ledger_path, warn=_ledger_warning)
    except ledger.LedgerError as exc:
        print(f"invalid ledger {ledger_path}: {exc}", file=sys.stderr)
        return 1
    linked_issues: dict[int, list[int]] = {}
    for pr, issue in args.linked_issue:
        linked_issues.setdefault(pr, []).append(issue)
    merged_prs = [
        {"number": pr, "issue_numbers": linked_issues.get(pr, [])} for pr in args.merged_pr
    ]
    try:
        plan = capture.reconcile_session(
            records,
            merged_prs,
            config=config,
            capture_capability_available=args.capture_capability == "available",
        )
    except capture.CaptureError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    payload = {
        "contract": capture.contract_as_dict(config)["reconcile"],
        "mode": "live-plan" if args.live else "dry-run",
        "no_mutations": True,
        "ledger_path": str(ledger_path),
        "reconcile": plan,
    }
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"keel capture-reconcile — {plan['status']}  {ledger_path}")
        for result in plan["results"]:
            print(f"  PR #{result['pr']}  {result['status']}  {result['reason']}")
            for action in result["actions"]:
                print(f"    DRY-RUN: {action['type']}  {action['idempotency_key']}")
    return 0 if plan["status"] != "blocked" else 1


def _cmd_step_verify(args: argparse.Namespace) -> int:
    try:
        handoff = _read_json_object(args.handoff_file)
        evidence_report = _read_json_object(args.evidence_report)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    # `step-verify` checks a supplied handoff against a supplied evidence report and
    # builds the contract scaffold locally, so `--project` is optional. Supply it and the
    # required evidence is derived from the same `knobs.team` the ship run resolved —
    # without it a project whose tier-3 review is the jury would be verified against the
    # tier-derived reviewer bench, which is the disagreement #1014 exists to close.
    assignment, distinct_vendors = None, None
    if args.project is not None:
        try:
            step_config = cfg.load_config(args.project)
        except cfg.ConfigError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        assignment = _review_assignment(step_config, args, tier=args.review_tier)
        distinct_vendors = step_config.knobs.evidence_require_distinct_vendors
    review_contract = ship.resolve_review_contract(
        tier=args.review_tier,
        assignment=assignment,
        require_distinct_vendors=distinct_vendors,
        reviewer_override=args.reviewers,
        review_comments=args.review_comments,
        gates=(),
        policy_pack={},
        jury=args.jury,
        no_jury=args.no_jury,
        jury_advisory=args.jury_advisory,
    )
    try:
        report = stepverifier.verify_step_completion(
            step_id=args.step,
            handoff=handoff,
            evidence_report=evidence_report,
            review_contract=review_contract,
            dry_run=args.dry_run,
            enforced=not args.not_enforced,
        )
    except KeyError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    payload = {
        "contract": stepverifier.contract_as_dict(
            review_contract,
            dry_run=args.dry_run,
            enforced=not args.not_enforced,
        ),
        "verification": report,
    }
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"keel step-verify — {report['status']}  {args.step}")
        if report["missing"]:
            print(f"  missing       : {', '.join(report['missing'])}")
        print(f"  required      : {len(report['required_evidence'])}")
    return 0 if report["status"] == "pass" else 1


def _cmd_runcontrols(args: argparse.Namespace) -> int:
    try:
        events = _read_json_list(args.events_file, missing_ok=True)
        event = _event_from_args(args)
        step_caps = _step_caps_from_args(args.step_cap)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if event:
        events.append(event)
        if not args.dry_run:
            _write_json_list(args.events_file, events)
    report = runcontrols.evaluate_run_controls(
        events,
        max_work_units=args.max_work_units,
        default_step_cap=args.default_step_cap,
        step_caps=step_caps,
        identical_action_threshold=args.identical_action_threshold,
        alternating_diff_window=args.alternating_diff_window,
    )
    attribution = runcontrols.fix_attribution(events)
    payload = {
        "contract": runcontrols.contract_as_dict(),
        "path": args.events_file,
        "appended": bool(event) and not args.dry_run,
        "event": event,
        "run_controls": report,
        "fix_attribution": attribution,
    }
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"keel runcontrols — {report['status']}  {args.events_file}")
        print(f"  events        : {report['summary']['event_count']}")
        print(f"  work units    : {report['summary']['work_units']}")
        print(f"  attribution   : {attribution['sentence']}")
        if report["reason"]:
            reason = report["reason"]
            print(f"  halt          : {reason['reason']} ({reason['scope']})")
    return 0 if report["status"] == "pass" else 1


def _fixloop_config_path(args: argparse.Namespace) -> str:
    return args.path or str(Path(args.root) / ".keel" / "project.yaml")


def _fixloop_assignment(args: argparse.Namespace) -> tuple[dict[str, Any] | None, str | None]:
    """``(assignment, error)`` — the resolved team for a fix round, or why there is none.

    The same resolution every review-aware command reads (:func:`_review_assignment`),
    because the fix seat *is* part of the review contract: ``team.fix`` defaults to the
    alias ``implementer``, and the seat it resolves to is whoever s4 dispatched.

    **An unreadable config is a refusal, not a default.** Falling back to an unconfigured
    policy here answers "the host fixes" — silently, and identically to a project that
    really has no policy. That is the failure #1016 exists to prevent, reached by a
    missing file instead of by a decision: run the command one directory too high and a
    delegate's findings land on the host with `warnings: []` and exit 0. An operator who
    means it says so with ``--no-project``.
    """
    if args.no_project:
        return (
            team.resolve_assignment(
                team.TeamPolicy(),
                tier=args.tier,
                role=args.role,
                default_count=ship.reviewer_count(args.tier or 2),
                delegate=args.delegate,
                host_agent=args.host_agent or agents.HOST_DEFAULT,
            ),
            None,
        )
    try:
        config = cfg.load_config(_fixloop_config_path(args))
    except FileNotFoundError:
        return None, "no such file"
    except cfg.ConfigError as exc:
        return None, str(exc)
    return _review_assignment(config, args, tier=args.tier), None


def _cmd_fixloop_brief(args: argparse.Namespace) -> int:
    """Render the s9 fix brief and name the seat that fixes this round."""
    try:
        raw = json.loads(Path(args.findings).read_text(encoding="utf-8"))
        parsed = fixloop.parse_findings(raw)
    except OSError as exc:
        print(f"cannot read --findings {args.findings}: {exc}", file=sys.stderr)
        return 1
    except json.JSONDecodeError as exc:
        print(f"--findings {args.findings} is not valid JSON: {exc}", file=sys.stderr)
        return 1
    except fixloop.FixloopError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    assignment, config_error = _fixloop_assignment(args)
    if config_error is not None:
        document = fixloop.no_config_document(
            path=_fixloop_config_path(args), reason=config_error, round_number=args.round
        )
        if args.json:
            print(json.dumps(document, indent=2, sort_keys=True))
        print(document["next_action"], file=sys.stderr)
        return 1
    try:
        document = fixloop.brief_document(
            assignment=assignment,
            findings=parsed,
            pr_number=args.pr,
            round_number=args.round,
            budget=args.budget,
            unavailable=tuple(args.unavailable),
            host_agent=args.host_agent or agents.HOST_DEFAULT,
            head_sha=args.head,
            issue_number=args.issue,
            fix_sha=args.fix_sha,
            prompt_file=args.out or "-",
            cwd=args.cwd,
            timeout=args.timeout,
            project=args.path,
        )
    except fixloop.FixloopError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(document["brief"], encoding="utf-8")
    if args.json:
        print(json.dumps(document, indent=2, sort_keys=True))
    else:
        print(document["brief"], end="")
    for warning in document["warnings"]:
        print(f"warning: {warning}", file=sys.stderr)
    # Fail closed: a spent budget or an unreachable ladder is not a round to dispatch.
    return 1 if document["blocked"] else 0


_LOOP_OFF = "off"


def _loop_policy(args: argparse.Namespace) -> tuple[loop.LoopPolicy | None, str, str | None]:
    """``(policy, status, reason)`` — the loop policy for this run, or why there is none.

    ``--max-iterations`` is an explicit budget and needs no config. Otherwise the project's
    ``knobs.loop`` and the ``--loop`` flag resolve the policy exactly as ``keel ship``
    resolved it — the same :func:`keel.loop.resolve`, so the published ``source`` is the
    truth — and **a policy that is off is a refusal, not a default**, as an unreadable
    config is, for the reason ``keel fixloop brief`` refuses: a loop whose budget came
    from nowhere is a loop nobody bounded.
    """
    if args.max_iterations is not None:
        return (
            loop.LoopPolicy(
                True,
                args.max_iterations,
                args.gate_output_max_bytes or loop.DEFAULT_GATE_OUTPUT_MAX_BYTES,
                loop.SOURCE_BUDGET_FLAG,
                loop.WRAPS_IMPLEMENTATION if args.tdd else loop.WRAPS_IMPLEMENT,
            ),
            "ok",
            None,
        )
    try:
        config = cfg.load_config(_fixloop_config_path(args))
    except FileNotFoundError:
        return None, "no-config", "no such file"
    except cfg.ConfigError as exc:
        return None, "no-config", str(exc)
    mode = tdd.resolve_mode(config.knobs.implement_mode, flag=args.tdd)
    policy = loop.resolve(config.knobs.loop, flag=args.loop, implement_mode=mode.name)
    if not policy.enabled:
        return None, _LOOP_OFF, "knobs.loop is absent or enabled: false, and --loop was not passed"
    if args.gate_output_max_bytes:
        policy = loop.LoopPolicy(
            policy.enabled,
            policy.max_iterations,
            args.gate_output_max_bytes,
            policy.source,
            policy.wraps,
        )
    return policy, "ok", None


def _print_text(text: str) -> None:
    """Write text the console codec may not be able to encode, without dying.

    Gate output carries whatever a test runner printed — ``✓``, ``→`` — and a Windows
    pipe defaults to a codec that cannot encode them; a brief that was already written to
    ``--out`` must not turn into a traceback on the way to stdout.
    """
    try:
        sys.stdout.write(text)
    except UnicodeEncodeError:
        encoding = sys.stdout.encoding or "utf-8"
        sys.stdout.write(text.encode(encoding, "backslashreplace").decode(encoding))


def _cmd_loop_brief(args: argparse.Namespace) -> int:
    """Decide iteration ``k``'s outcome and render iteration ``k+1``'s brief (#1165)."""
    try:
        base = Path(args.brief).read_text(encoding="utf-8")
        gate_results = loop.parse_gates(json.loads(Path(args.gates).read_text(encoding="utf-8")))
    except OSError as exc:
        print(f"cannot read the loop inputs: {exc}", file=sys.stderr)
        return 1
    except json.JSONDecodeError as exc:
        print(f"--gates {args.gates} is not valid JSON: {exc}", file=sys.stderr)
        return 1
    except loop.LoopError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    policy, status, reason = _loop_policy(args)
    if policy is None:
        path = _fixloop_config_path(args)
        next_action = (
            f"the loop is off for {path} ({reason}); pass --loop to switch it on against "
            "the project's numbers, or an explicit --max-iterations"
            if status == _LOOP_OFF
            else f"cannot read {path} ({reason}); knobs.loop is the budget, so this is a "
            "refusal — name the project with --project/--root, or pass an explicit "
            "--max-iterations"
        )
        document = {
            "schema_version": loop.SCHEMA_VERSION,
            "status": status,
            "path": path,
            "reason": reason,
            "next_action": next_action,
        }
        if args.json:
            print(json.dumps(document, indent=2, sort_keys=True))
        print(document["next_action"], file=sys.stderr)
        return 1
    try:
        document = loop.brief_document(
            base,
            iteration=args.iteration,
            gates=gate_results,
            policy=policy,
            title=args.title,
            prompt_file=args.out or "-",
        )
    except loop.LoopError as exc:
        # An empty gate report, or a base brief that is already a rendered one.
        print(str(exc), file=sys.stderr)
        return 1
    if args.out and document["brief"] is not None:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(document["brief"], encoding="utf-8")
    if args.json:
        print(json.dumps(document, indent=2, sort_keys=True))
    elif document["brief"] is not None:
        _print_text(document["brief"])
    else:
        print(document["next_action"])
    # Fail closed: a spent budget is the blocked-issue path, not an iteration to run.
    return 1 if document["decision"]["blocked"] else 0


def _panel_payload(panel: jury.Panel) -> dict[str, Any]:
    """The jury panel as machine-readable s9 input: ballots plus gating findings."""
    return {
        "size": panel.size,
        "vendors": list(panel.vendors),
        "ballots": [
            {
                "reviewer": ballot.reviewer,
                "verdict": ballot.verdict,
                "vendor": ballot.vendor,
                "model": ballot.model,
                "verified_count": ballot.verified_count,
            }
            for ballot in panel.ballots
        ],
        "findings": [
            {
                "severity": finding.severity,
                "message": finding.message,
                "source": finding.source,
                "path": finding.path,
                "line": finding.line,
                "decision": fnd.decision_for(finding.severity),
            }
            for finding in jury.verified_findings(panel)
        ],
    }


def _bundle_flag(args: argparse.Namespace) -> str:
    """Which flag supplied the review bundle, for error messages."""
    return "from-jury" if args.from_jury is not None else "reviews"


def _bundle_path(args: argparse.Namespace) -> str:
    return args.from_jury if args.from_jury is not None else args.reviews


def _review_bundle(
    args: argparse.Namespace,
) -> tuple[tuple[review.ReviewItem, ...], dict[str, Any] | None, jury.Panel | None]:
    """The verdicts to post, and the jury record that accompanies them (#1015).

    Two sources, never both. ``--reviews`` is the host-supplied bundle: the host
    ran the reviewers and hands keel their content. ``--from-jury`` is an ai-jury
    JSON report, whose per-reviewer ballots *are* the review on a tier whose
    ``knobs.team`` policy makes the jury the panel — one head-pinned verdict per
    ballot, carrying the vendor and model that actually produced it, plus the
    panel's own consensus record as the jury verdict. That is the point of the
    mapping: the panel is dispatched once and its ballots become s7 evidence,
    instead of paying for host reviewers *and* a panel over the same diff.
    """
    if args.from_jury is None:
        raw = json.loads(Path(args.reviews).read_text(encoding="utf-8"))
        return review.parse_reviews(raw), None, None
    panel = jury.parse_panel(Path(args.from_jury).read_text(encoding="utf-8"))
    if panel is None:
        raise ValueError(
            f"--from-jury {args.from_jury} is not an ai-jury report carrying per-reviewer "
            "ballots; produce one with `jury --format json` (report schema 1.1+), or supply "
            "the ballots directly with --reviews"
        )
    if not panel.ballots:
        raise ValueError(
            f"--from-jury {args.from_jury} carries no panelist ballot; the panel returned no "
            "review to post, so there is no s7 evidence to map"
        )
    return (
        review.parse_reviews([dict(item) for item in panel.reviews()]),
        jury.jury_verdict(panel),
        panel,
    )


def _attribution_report(check: dict[str, Any], *, pr: int | str) -> str:
    """Render an :func:`keel.evidence.early_attribution_check` result for an operator (#1504).

    Only called with a result that has an error or a warning, so ``fix_command`` is set.
    """
    lines = [*check["errors"], *check["warnings"], f"Fix: {check['fix_command']}"]
    return f"PR #{pr} attribution: " + " ".join(lines)


def _soft_fetch(fetch: Callable[[], Any]) -> Any:
    """Run a GitHub read; any failure reads as "nothing fetched" (``None``).

    The early attribution check is advisory plumbing around a ship run. A label check must
    never abort ship, so no failure of the context reads it needs (a missing owner, ``gh``
    failing, a malformed payload) is allowed to escape.
    """
    try:
        return fetch()
    except Exception:
        return None


def _ship_pr_governance(
    args: argparse.Namespace, config: cfg.ProjectConfig, labels: list[str]
) -> tuple[bool, str | None, dict[str, Any]]:
    """Whether the evidence gate governs ``keel ship --pr N``'s PR, and its implementer (#1504).

    The same decision `keel review` reaches for the same pull request: the PR's *own* head
    ref (from the pulls API, not the checkout, which may be any branch), its comments and
    reviews, its labels and the ship_run ledger record (``--ledger-jsonl`` when given).
    Reads that fail arm nothing, so they never turn an ungoverned PR into a refused one.
    The implementer is the ledger record's, for the fix command when ``--implementer`` is
    not given.
    """
    pr_ref = ["repos", _soft_fetch(lambda: _owner_repo(config)), "pulls", str(args.pr)]
    owner_known = pr_ref[1] is not None
    pr = _soft_fetch(lambda: _gh_json(pr_ref, cwd=args.root)) if owner_known else None
    head = pr.get("head") if isinstance(pr, dict) else None
    head_ref = head.get("ref") if isinstance(head, dict) else None
    head_sha = head.get("sha") if isinstance(head, dict) else None
    if not isinstance(head_sha, str) or not head_sha:
        head_sha = None
    pr_title = pr.get("title") if isinstance(pr, dict) and isinstance(pr.get("title"), str) else ""
    comments = (
        _soft_fetch(
            lambda: _gh_json_list(
                ["repos", pr_ref[1], "issues", str(args.pr), "comments"], cwd=args.root
            )
        )
        if owner_known
        else None
    )
    reviews = (
        _soft_fetch(lambda: _gh_json_list([*pr_ref, "reviews"], cwd=args.root))
        if owner_known
        else None
    )
    record = _merge_ledger_record(args, config)
    governed = _attribution_gate_enforced(
        config,
        labels,
        head_ref=head_ref if isinstance(head_ref, str) else None,
        pr_comments=comments,
        pr_reviews=reviews,
        ledger_record=record,
    )
    return (
        governed,
        evidence.ledger_implementer(record),
        {
            "comments": comments if isinstance(comments, list) else [],
            "reviews": reviews if isinstance(reviews, list) else [],
            "head_sha": head_sha,
            "pr_title": pr_title,
            # The early check only reports a verdict pinned to the current head.
            # Covered ancestors are earlier heads and do not block (#1590).
            "covered_heads": (),
        },
    )


def _attribution_gate_enforced(
    config: cfg.ProjectConfig,
    labels: list[str],
    *,
    head_ref: str | None,
    pr_comments: list[dict[str, Any]] | None,
    pr_reviews: list[dict[str, Any]] | None,
    ledger_record: dict[str, object] | None,
) -> bool:
    """Whether the evidence gate governs this pull request, as `evidence-verify` decides it.

    The attribution rule only bites on a governed PR (#1504), so every early check asks
    this before refusing: a PR keel does not govern, or one carrying the waiver label,
    is never refused.
    """
    return bool(
        evidence.gate_decision(
            labels,
            config.knobs.evidence_gate_label,
            waiver_label=evidence.DEFAULT_WAIVER_LABEL,
            head_ref=head_ref,
            pr_comments=pr_comments,
            pr_reviews=pr_reviews,
            ledger_records=_ship_run_records(ledger_record),
        )["enforced"]
    )


def _insubstantial_refusal(findings: list[dict[str, Any]], *, posting: bool) -> str | None:
    """The one-line refusal when an insubstantial verdict would block the merge (#1590)."""
    blocking = [finding for finding in findings if finding.get("severity") == "major"]
    if not blocking:
        return None
    detail = "; ".join(str(finding.get("message") or "") for finding in blocking)
    lead = "refused, nothing is posted: " if posting else ""
    return (
        f"{lead}review-verdict-insubstantial: {detail} "
        "Ask that reviewer for a concrete verdict pinned to the current head."
    )


#: Sorts after any comment GitHub has already stamped. A brand-new post gets this.
#: An edit keeps the comment's real ``created_at`` instead (#1590).
_PENDING_VERDICT_AT = "9999-12-31T23:59:59Z"


def _pending_verdict_created_at(comments: object, post: review.PostTarget) -> str:
    """When the pending verdict will sit once posted.

    A new comment sorts last. An edit of an existing marker/run-id comment keeps
    that comment's ``created_at`` — ``github.edit_issue_comment`` does not move
    it, and the gate orders by ``created_at`` — so a newer verdict from the same
    reviewer stays newer (#1590).
    """
    if not isinstance(comments, list):
        return _PENDING_VERDICT_AT
    match = _find_comment_match(
        [comment for comment in comments if isinstance(comment, dict)],
        marker=post.marker,
        run_id=post.run_id,
    )
    if match is None:
        return _PENDING_VERDICT_AT
    stamped = match.get("created_at")
    if isinstance(stamped, str) and stamped:
        return stamped
    return _PENDING_VERDICT_AT


def _review_context_items(
    artifacts_ctx: dict[str, Any],
    pending_bodies: list[str],
    *,
    pending_created_at: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Comments and reviews already on the PR, then the verdicts this run would post.

    A body with no stamp sorts after anything already posted (``created_at`` is
    lexical), so a concrete verdict this run is about to post replaces that
    reviewer's thin one. A stamp is the existing comment's ``created_at`` when
    this run will edit it in place.
    """
    stamps = pending_created_at or ()
    pending = [
        {
            "body": body,
            "author_association": "OWNER",
            "created_at": stamps[index] if index < len(stamps) else _PENDING_VERDICT_AT,
        }
        for index, body in enumerate(pending_bodies)
    ]
    comments = artifacts_ctx.get("pr_comments")
    reviews = artifacts_ctx.get("pr_reviews")
    return [
        *(comments if isinstance(comments, list) else []),
        *(reviews if isinstance(reviews, list) else []),
        *pending,
    ]


def _review_insubstantial_problem(
    args: argparse.Namespace,
    config: cfg.ProjectConfig,
    artifacts_ctx: dict[str, Any],
    pending_posts: list[review.PostTarget],
) -> str | None:
    """The refusal ``keel review --live`` prints for a blocking insubstantial verdict.

    Same gate as attribution: a pull request the evidence gate does not govern is
    never refused here. Labels that are absent or ``None`` are unknown, not empty.
    """
    labels = artifacts_ctx.get("pr_labels")
    if not isinstance(labels, list):
        return None
    comments = artifacts_ctx.get("pr_comments")
    reviews = artifacts_ctx.get("pr_reviews")
    head_ref = artifacts_ctx.get("head_ref")
    if not _attribution_gate_enforced(
        config,
        labels,
        head_ref=head_ref if isinstance(head_ref, str) else None,
        pr_comments=comments if isinstance(comments, list) else None,
        pr_reviews=reviews if isinstance(reviews, list) else None,
        ledger_record=_merge_ledger_record(args, config),
    ):
        return None
    head_sha = artifacts_ctx.get("head_sha")
    if not isinstance(head_sha, str) or not head_sha:
        return None
    covered = artifacts_ctx.get("covered_heads") or ()
    findings = evidence.blocking_insubstantial_verdicts(
        _review_context_items(
            artifacts_ctx,
            [post.body for post in pending_posts],
            pending_created_at=[
                _pending_verdict_created_at(comments, post) for post in pending_posts
            ],
        ),
        head_sha=head_sha,
        covered_heads=covered if isinstance(covered, (list, tuple)) else (),
        enforced=True,
        pr_title=artifacts_ctx.get("pr_title")
        if isinstance(artifacts_ctx.get("pr_title"), str)
        else "",
    )
    return _insubstantial_refusal(findings, posting=True)


def _ship_insubstantial_problem(context: dict[str, Any] | None) -> str | None:
    """The refusal ``keel ship`` prints for a blocking insubstantial verdict (#1590).

    ``context`` is what :func:`_ship_pr_governance` already read. No head means the
    pin cannot be checked, so this stays quiet and the merge gate still decides.
    """
    if not isinstance(context, dict):
        return None
    head_sha = context.get("head_sha")
    if not isinstance(head_sha, str) or not head_sha:
        return None
    comments = context.get("comments")
    reviews = context.get("reviews")
    covered = context.get("covered_heads") or ()
    findings = evidence.blocking_insubstantial_verdicts(
        [
            *(comments if isinstance(comments, list) else []),
            *(reviews if isinstance(reviews, list) else []),
        ],
        head_sha=head_sha,
        covered_heads=covered if isinstance(covered, (list, tuple)) else (),
        enforced=True,
        pr_title=context.get("pr_title") if isinstance(context.get("pr_title"), str) else "",
    )
    return _insubstantial_refusal(findings, posting=False)


def _review_attribution_problem(
    args: argparse.Namespace,
    config: cfg.ProjectConfig,
    artifacts_ctx: dict[str, Any],
) -> str | None:
    """The refusal ``keel review --live`` prints when the PR has no ``agent:`` label (#1504).

    Mirrors where the same rule bites later: ``evidence-verify`` / ``keel merge`` only
    check attribution on a pull request the evidence gate is enforced on, so a PR keel is
    not governing is never refused here. Labels that are absent or ``None`` are *unknown*,
    not empty: ``None`` means "go on". A missing ``model:`` label only warns on stderr.
    The fix command carries the real labels when the PR's ship_run ledger record names
    the implementer.
    """
    # `.get`: a hand-built artifacts mapping (`swarm-review`'s tests) may carry no labels or
    # comments at all, which reads as "nothing to gate on", not as an error.
    labels = artifacts_ctx.get("pr_labels")
    if labels is None:
        return None
    record = _merge_ledger_record(args, config)
    if not _attribution_gate_enforced(
        config,
        labels,
        head_ref=artifacts_ctx.get("head_ref"),
        pr_comments=artifacts_ctx.get("pr_comments"),
        pr_reviews=artifacts_ctx.get("pr_reviews"),
        ledger_record=record,
    ):
        return None
    check = evidence.early_attribution_check(
        labels, pr=args.pr, implementer=evidence.ledger_implementer(record)
    )
    if check["ok"]:
        if check["warnings"]:
            print(f"warning: {_attribution_report(check, pr=args.pr)}", file=sys.stderr)
        return None
    # The fix command stays the last line on its own, so it can be copied as is.
    return (
        "refused, nothing is posted: apply the labels, then re-run keel review.\n"
        + _attribution_report(check, pr=args.pr)
    )


def _review_evidence_args(args: argparse.Namespace, dry_run: bool) -> argparse.Namespace:
    """The evidence reader's arguments for one ``keel review`` run."""
    return argparse.Namespace(
        pr=args.pr,
        issue=args.issue,
        pr_body_file=None,
        pr_comments_json=None,
        issue_comments_json=None,
        pr_reviews_json=None,
        changed_file=tuple(args.changed_file or ()),
        head_sha=args.head_sha,
        head_ref=None,
        pr_label=(),
        dry_run=dry_run,
        root=args.root,
    )


def _review_tier_and_contract(
    args: argparse.Namespace,
    config: cfg.ProjectConfig,
    artifacts_ctx: dict[str, Any],
    panel: jury.Panel | None,
) -> tuple[int | None, dict[str, Any]]:
    """The tier ``keel review`` reads off the pull request's diff, and its review contract.

    One function for ``keel review`` and ``swarm-review`` (#1423), so the count a swarm
    plans its seats against is the count ``keel review`` refuses to under-post.
    """
    changed_files = artifacts_ctx["changed_files"]
    # Absent from a hand-built artifacts mapping = no evidence, so the path decides.
    artifacts_patches = artifacts_ctx.get("patches")
    tier = (
        classify.tier_for_files(
            changed_files,
            tier3_globs=config.knobs.tier3_globs,
            docs_globs=config.knobs.docs_gate_paths,
            allowlist_globs=config.knobs.docs_only_allowlist,
            patches=artifacts_patches,
        )
        if changed_files
        else None
    )
    review_contract = ship.resolve_review_contract(
        tier=tier,
        reviewer_override=args.reviewers,
        gates=config.gates,
        policy_pack=config.policy_pack,
        require_distinct_vendors=config.knobs.evidence_require_distinct_vendors,
        assignment=_review_assignment(config, args, tier=tier),
        # The same three flags every other review-aware surface accepts (#1043). They
        # never move the bench — that is a pure function of config + tier + role +
        # `--reviewers` / `--review-delegate` — but they own the jury line, and a
        # surface that cannot hear them resolves a different one: on a plain tier-3
        # config `keel review --verify` reported `jury-verdict` as required while the
        # `keel ship --no-jury` run that produced the PR was told never to post it.
        jury=args.jury,
        no_jury=args.no_jury,
        jury_advisory=args.jury_advisory,
        # The panel that ran sizes the bench it has to fill: `--from-jury` knows how
        # many ballots came back, so a jury-panel tier requires exactly those and the
        # posting side cannot disagree with the gate that reads them back (#1015).
        # Orthogonal to the flags above: `--from-jury` says where the verdicts come
        # from, the flags say whether the contract requires a jury verdict at all, and
        # a jury-panel tier outranks both (`ship.resolve_jury`).
        jury_panel_size=None if panel is None else panel.size,
        # …and the panel's vendor span travels with its size, for the same reason. The
        # panel is right here, so this run can measure what `evidence-verify` will later
        # recompute from the `vendors: N` line `jury_verdict` posts. Passing the size
        # alone left the two disagreeing on a *non-panel* tier: a short panel's
        # `jury-verdict` is downgraded gating -> advisory and dropped from the required
        # evidence by the gate, while this surface — seeing no vendor count — kept
        # resolving `gating` and reported a requirement the gate would not enforce.
        jury_participating_vendors=None if panel is None else len(panel.vendors),
    )
    return tier, review_contract


def _cmd_review(args: argparse.Namespace) -> int:
    if args.dry_run and args.live:
        print("--dry-run and --live cannot be used together", file=sys.stderr)
        return 1
    if (args.reviews is None) == (args.from_jury is None):
        print(
            "exactly one of --reviews or --from-jury is required: the review bundle is "
            "either the host's or the jury panel's, never both",
            file=sys.stderr,
        )
        return 1
    dry_run = not args.live
    try:
        config = cfg.load_config(args.path)
    except FileNotFoundError:
        print(f"no such config: {args.path}", file=sys.stderr)
        return 1
    except cfg.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    config = _effective_base_config(config, args.pr, args.root)

    report = runtime.detect(args.root)
    evaluation = runtime.evaluate(runtime.CapabilityRequirement(required=("gh", "gh-auth")), report)
    transport = github_transport.resolve(report)
    if not evaluation.ok or not transport.supports("comments"):
        print(evaluation.render(), file=sys.stderr)
        print(transport.render(), file=sys.stderr)
        return 1

    try:
        reviews, jury_record, panel = _review_bundle(args)
    except OSError as exc:
        print(f"cannot read --{_bundle_flag(args)} {_bundle_path(args)}: {exc}", file=sys.stderr)
        return 1
    except json.JSONDecodeError as exc:
        print(
            f"--{_bundle_flag(args)} {_bundle_path(args)} is not valid JSON: {exc}", file=sys.stderr
        )
        return 1
    except (review.ReviewError, jury.JuryReportError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1

    closure_record: dict[str, object] | None = None
    if args.closure is not None:
        try:
            closure_record = _read_json_object(args.closure)
        except OSError as exc:
            print(f"cannot read --closure {args.closure}: {exc}", file=sys.stderr)
            return 1
        except (json.JSONDecodeError, ValueError) as exc:
            print(f"--closure {args.closure} must be a JSON object: {exc}", file=sys.stderr)
            return 1

    try:
        approved_scopes, approval_source, approval_operator, consent_mode = _approved_consent(
            args, config, True
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    operator_consent = consent.build_consent_contract(
        command="review",
        side_effects=("comments",),
        dry_run=dry_run,
        approved_scopes=approved_scopes,
        approval_source=approval_source,
        mode=consent_mode,
        operator=approval_operator,
        target=f"PR #{args.pr}",
    )
    consent_ok, consent_message = consent.assert_operator_consent(operator_consent)
    if not consent_ok:
        print(consent_message, file=sys.stderr)
        return 1

    try:
        owner_repo = _owner_repo(config)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        artifacts_ctx = _load_evidence_artifacts(_review_evidence_args(args, dry_run), config)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if not dry_run:
        attribution_problem = _review_attribution_problem(args, config, artifacts_ctx)
        if attribution_problem is not None:
            print(attribution_problem, file=sys.stderr)
            return 1
    # `swarm-review` posts what its seats reviewed at one head (#1423): a pull request
    # whose head moved since is not posted to. `keel review`'s own parser sets no pin.
    expected_head = getattr(args, "expected_head_sha", None)
    if expected_head and artifacts_ctx["head_sha"] != expected_head:
        print(
            f"PR #{args.pr}'s head is {artifacts_ctx['head_sha'] or 'unreadable'}, not the "
            f"{expected_head} the verdicts were written for; nothing is posted",
            file=sys.stderr,
        )
        return 1
    tier, review_contract = _review_tier_and_contract(args, config, artifacts_ctx, panel)
    required_count = review_contract["reviewers"]["count"]

    try:
        plan = review.build_review_plan(
            reviews,
            required_count=required_count,
            head_sha=artifacts_ctx["head_sha"],
            pull_request=args.pr,
            issue=artifacts_ctx["issue"],
            run_id=args.run_id,
            tier=tier,
            closure_record=closure_record,
            jury_record=jury_record,
        )
    except review.ReviewError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    if not dry_run:
        # After the plan exists, so a verdict this run is about to post counts as the
        # reviewer's latest. The same findings `keel merge` would block on (#1590).
        substance_problem = _review_insubstantial_problem(
            args,
            config,
            artifacts_ctx,
            [post for post in plan.posts if post.artifact == "review-verdict"],
        )
        if substance_problem is not None:
            print(substance_problem, file=sys.stderr)
            return 1

    posted: list[dict[str, object]] = []
    for post in plan.posts:
        if dry_run:
            posted.append(
                {
                    "artifact": post.artifact,
                    "target": {"kind": post.target_kind, "number": post.target_number},
                    "run_id": post.run_id,
                    "action": "dry-run",
                }
            )
            if not args.json:
                print(
                    f"DRY-RUN: would post {post.artifact} to "
                    f"{post.target_kind}:{post.target_number} (run-id {post.run_id})"
                )
            continue
        try:
            result, error = _post_artifact_comment(
                owner_repo,
                target_kind=post.target_kind,
                target_number=post.target_number,
                artifact=post.artifact,
                marker=post.marker,
                body=post.body,
                run_id=post.run_id,
                transport_name=transport.name,
                dry_run=False,
                cwd=args.root,
            )
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if error is not None:
            print(error, file=sys.stderr)
            return 1
        posted.append(result)

    verification: dict[str, object] | None = None
    if args.verify and not dry_run:
        verification = _verify_merge_evidence(
            argparse.Namespace(
                pr=args.pr,
                issue=args.issue,
                root=args.root,
                reviewers=args.reviewers,
                review_comments="inline",
                # What the operator typed, not a hardcoded false: the re-verification
                # has to be the same contract this command just posted against (#1043).
                jury=args.jury,
                no_jury=args.no_jury,
                jury_advisory=args.jury_advisory,
                gate_label=None,
                waiver_label=None,
            ),
            config,
            phase=evidence.PHASE_ALL,
        )

    result_payload = {
        "schema_version": review.SCHEMA_VERSION,
        # The contract this posting run resolved, published for the same reason `plan`
        # and `ship` publish theirs: the six review-aware surfaces are only checkable
        # against each other if each one says which contract it resolved (#1043).
        "review_contract": review_contract,
        "plan": plan.as_dict(),
        "dry_run": dry_run,
        "transport": transport.name,
        "posted": posted,
        "consent": operator_consent["status"],
        "verification": verification,
        # The panel's verified consensus findings, already in keel's severity
        # vocabulary, so s9 consumes a jury panel's output exactly as it consumes a
        # host reviewer's: critical/major block, minor is a gated suggestion, nit is
        # advisory. Absent (`None`) on the host-bundle path, where the host already
        # holds the findings it supplied.
        "panel": None if panel is None else _panel_payload(panel),
    }
    if args.json:
        print(json.dumps(result_payload, indent=2, sort_keys=True))
    else:
        mode = "dry-run" if dry_run else "live"
        print(f"keel review — {mode}  PR #{args.pr}  (base {config.base_branch})")
        print(f"  tier          : {tier if tier is not None else 'unresolved'}")
        print(f"  required      : {required_count}")
        jury_line = review_contract["jury"]
        print(f"  jury          : {jury_line['mode']} ({jury_line['reason']})")
        print(f"  supplied      : {plan.supplied_count}")
        print(f"  posts         : {len(plan.posts)}")
        if verification is not None:
            print(f"  verify        : {verification['verification']['status']}")
    if verification is not None and verification["verification"]["status"] != "pass":
        return 1
    return 0


def _cmd_review_cycle_summary(args: argparse.Namespace) -> int:
    try:
        raw = json.loads(Path(args.findings).read_text(encoding="utf-8"))
    except OSError as exc:
        print(f"cannot read --findings {args.findings}: {exc}", file=sys.stderr)
        return 1
    except json.JSONDecodeError as exc:
        print(f"--findings {args.findings} is not valid JSON: {exc}", file=sys.stderr)
        return 1
    try:
        reviewers = review.parse_cycle_reviewers(raw)
    except review.ReviewError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    body = artifacts.render_review_cycle_summary(
        reviewers=list(reviewers),
        head_sha=args.head_sha,
        run_id=args.run_id,
    )
    if args.json:
        print(
            json.dumps(
                {
                    "schema_version": artifacts.SCHEMA_VERSION,
                    "marker": artifacts.REVIEW_CYCLE_SUMMARY_MARKER,
                    "reviewers": len(reviewers),
                    "body": body,
                },
                indent=2,
                sort_keys=True,
            )
        )
    else:
        print(body, end="")
    return 0


def _cmd_jury_diff(args: argparse.Namespace) -> int:
    """Write the diff the jury reads, with the PR's base facts ahead of it (#1570).

    The s7 panel is dispatched by the adapter, which builds the diff itself; this is how
    that panel gets the same input the s8 ``jury`` gate gets (:func:`keel.jury.with_base_facts`).
    With ``team.jury.base_facts`` off, or no base facts stated, ``--out`` is ``--diff``
    unchanged. An unreadable pull request is fail-soft: a warning, and the diff alone.
    """
    try:
        config = cfg.load_config(args.path)
    except FileNotFoundError:
        print(f"no such config: {args.path}", file=sys.stderr)
        return 1
    except cfg.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    try:
        diff_text = Path(args.diff).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        print(f"cannot read --diff {args.diff}: {exc}", file=sys.stderr)
        return 1
    facts: str | None = None
    if config.knobs.team.jury_base_facts is True:
        if args.pr_body_file is not None:
            try:
                body = Path(args.pr_body_file).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                print(f"cannot read --pr-body-file {args.pr_body_file}: {exc}", file=sys.stderr)
                return 1
            facts = artifacts.base_facts_section(body)
        else:
            facts = _pr_base_facts(config, args.pr, root=args.root)
        if facts is None:
            print(
                "jury-diff: no base facts stated (or the PR body could not be read); "
                "the jury reads the diff alone",
                file=sys.stderr,
            )
    try:
        Path(args.out).write_text(jury.with_base_facts(diff_text, facts), encoding="utf-8")
    except OSError as exc:
        print(f"cannot write --out {args.out}: {exc}", file=sys.stderr)
        return 1
    return 0


def _cmd_attribution(args: argparse.Namespace) -> int:
    """Print keel's own attribution labels for a vendor/model pair.

    The one sanctioned way for an adapter to learn what to label a PR with (#1013).
    Every branch here is a thin wrapper over :mod:`keel.agents`; the labels are never
    composed in this function, so prose and CLI cannot drift apart.
    """
    config = None
    if args.config is not None:
        try:
            config = cfg.load_config(args.config)
        except FileNotFoundError:
            print(f"no such config: {args.config}", file=sys.stderr)
            return 1
        except cfg.ConfigError as exc:
            print(str(exc), file=sys.stderr)
            return 1

    vendor = args.vendor.strip().lower()
    if config is not None and vendor not in agents.known_vendors(config):
        # Only with a config in hand: without one keel cannot know which profiles
        # this project defines, and the ledger carries values written by older runs.
        known = ", ".join(sorted(agents.known_vendors(config)))
        print(
            f"unknown vendor {args.vendor!r}: not a built-in delegate vendor and not a "
            f"configured delegate profile. Known: {known}",
            file=sys.stderr,
        )
        return 1

    if args.profile is not None:
        if config is None:
            print("--profile requires --config to resolve the delegate profile", file=sys.stderr)
            return 1
        profile = agents.resolve_delegate_profile(config, args.profile)
        if profile is None:
            print(
                f"no delegate profile named {args.profile!r} in knobs.delegate_profiles",
                file=sys.stderr,
            )
            return 1
        # Compared against `label_vendor()`, which is the vendor this profile's
        # attribution reports — `vendor_label` when it declares one (#1129). Comparing
        # against the raw `vendor` refused the only spelling that is ever written into a
        # label, so `--vendor xai --profile grok` contradicted a profile whose own
        # attribution says `agent:xai`.
        if vendor != profile.label_vendor():
            # A contradiction, not a preference: one of the two would silently lose,
            # and attribution exists precisely to stop a guessed value being recorded.
            print(
                f"--vendor {args.vendor!r} contradicts profile {args.profile!r} "
                f"(vendor: {profile.label_vendor()})",
                file=sys.stderr,
            )
            return 1
        record = agents.profile_attribution(args.profile, profile, args.model)
    else:
        record = agents.attribution(vendor, args.model)

    if args.json:
        print(json.dumps(record, indent=2, sort_keys=True))
        return 0
    print(f"agent_label   : {record['agent_label']}")
    print(f"model_label   : {record['model_label'] or 'not recorded'}")
    print(f"system        : {record['system']}")
    if record.get("delegate_profile"):
        print(f"delegate_profile: {record['delegate_profile']}")
    return 0


_REPORT_RENDERERS = {
    "coverage": artifacts.render_coverage_delta,
    "deps-audit": artifacts.render_deps_audit,
    "flake-audit": artifacts.render_flake_audit,
    "scan-finding": artifacts.render_scan_finding_issue,
    "triage-audit": artifacts.render_triage_audit,
}

_REPORT_MARKERS = {
    "coverage": artifacts.COVERAGE_DELTA_MARKER,
    "deps-audit": artifacts.DEPS_AUDIT_MARKER,
    "flake-audit": artifacts.FLAKE_AUDIT_MARKER,
    "scan-finding": artifacts.SCAN_FINDING_MARKER,
    "triage-audit": artifacts.TRIAGE_AUDIT_MARKER,
}


def _cmd_render_report(args: argparse.Namespace) -> int:
    try:
        payload = json.loads(Path(args.payload).read_text(encoding="utf-8"))
    except OSError as exc:
        print(f"cannot read --payload {args.payload}: {exc}", file=sys.stderr)
        return 1
    except json.JSONDecodeError as exc:
        print(f"--payload {args.payload} is not valid JSON: {exc}", file=sys.stderr)
        return 1
    if not isinstance(payload, dict):
        print("--payload must be a JSON object of renderer fields", file=sys.stderr)
        return 1
    try:
        body = _REPORT_RENDERERS[args.kind](**payload)
    except TypeError as exc:
        print(f"--payload does not match the {args.kind} report fields: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(
            json.dumps(
                {
                    "schema_version": artifacts.SCHEMA_VERSION,
                    "kind": args.kind,
                    "marker": _REPORT_MARKERS[args.kind],
                    "body": body,
                },
                indent=2,
                sort_keys=True,
            )
        )
    else:
        print(body, end="")
    return 0


def _cmd_post_comment(args: argparse.Namespace) -> int:
    try:
        config = cfg.load_config(args.path)
    except FileNotFoundError:
        print(f"no such config: {args.path}", file=sys.stderr)
        return 1
    except cfg.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    marker = _comment_artifact_marker(args.artifact)
    try:
        target_kind, target_number = _parse_comment_target(args.target)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    try:
        body = Path(args.body_file).read_text(encoding="utf-8")
    except OSError as exc:
        print(f"cannot read --body-file {args.body_file}: {exc}", file=sys.stderr)
        return 1
    except UnicodeDecodeError:
        # Not an OSError, so without this it escaped as a traceback. keel's artifact
        # bodies are UTF-8 (closure comments carry "—", "→", "⚓"), but a shell that
        # redirected `keel ship --json` output on a non-UTF-8 locale writes something
        # else. Say so, rather than crashing before the marker check even runs.
        print(
            f"--body-file {args.body_file} is not valid UTF-8; "
            "re-render the artifact body as UTF-8",
            file=sys.stderr,
        )
        return 1
    if marker not in body:
        print(
            f"body for artifact {args.artifact} must contain marker {marker}",
            file=sys.stderr,
        )
        return 1
    if _looks_like_body_file_literal(body):
        print(
            "body appears to be a literal @/path reference; pass rendered markdown, "
            "not a shell-expanded placeholder",
            file=sys.stderr,
        )
        return 1

    report = runtime.detect(args.root)
    evaluation = runtime.evaluate(runtime.CapabilityRequirement(required=("gh", "gh-auth")), report)
    transport = github_transport.resolve(report)
    if not evaluation.ok or not transport.supports("comments"):
        print(evaluation.render(), file=sys.stderr)
        print(transport.render(), file=sys.stderr)
        return 1
    try:
        owner_repo = _owner_repo(config)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        payload, error = _post_artifact_comment(
            owner_repo,
            target_kind=target_kind,
            target_number=target_number,
            artifact=args.artifact,
            marker=marker,
            body=body,
            run_id=args.run_id,
            transport_name=transport.name,
            dry_run=args.dry_run,
            cwd=args.root,
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if error is not None:
        print(error, file=sys.stderr)
        return 1
    return _finish_post_comment(args, payload, code=0)


def _post_artifact_comment(
    owner_repo: str,
    *,
    target_kind: str,
    target_number: int,
    artifact: str,
    marker: str,
    body: str,
    run_id: str | None,
    transport_name: str,
    dry_run: bool,
    cwd: str,
) -> tuple[dict[str, object], str | None]:
    """Post or update one marker/run-id comment via the existing gh path.

    Returns a ``(payload, error)`` pair. ``error`` is ``None`` on success; on a gh
    mutation failure it is the message to surface. Raises ``ValueError`` only when
    the comment fetch itself fails. Dry runs plan the action and never mutate.
    """
    existing = _gh_json_list(
        ["repos", owner_repo, "issues", str(target_number), "comments"], cwd=cwd
    )
    match = _find_comment_match(existing, marker=marker, run_id=run_id)
    body = _with_run_id_marker(body, run_id)
    payload: dict[str, object] = {
        "schema_version": "keel.post-comment.v1",
        "target": {"kind": target_kind, "number": target_number},
        "artifact": artifact,
        "marker": marker,
        "transport": transport_name,
        "run_id": run_id,
        "dry_run": dry_run,
    }
    if dry_run:
        payload["action"] = "edit" if match else "post"
        payload["comment_id"] = match.get("id") if match else None
        return payload, None

    if match:
        comment_id = match.get("id")
        if not isinstance(comment_id, int):
            return payload, "matching comment is missing an integer id"
        result = github.edit_issue_comment(owner_repo, comment_id, body, cwd=cwd)
        payload["action"] = "edited"
        payload["comment_id"] = comment_id
    else:
        result = github.post_issue_comment(owner_repo, target_number, body, cwd=cwd)
        payload["action"] = "posted"
    if not result.ok:
        return payload, result.output.strip() or "gh comment mutation failed"
    try:
        response = json.loads(result.stdout or "{}")
    except json.JSONDecodeError:
        response = {}
    if isinstance(response, dict):
        payload["comment_id"] = response.get("id", payload.get("comment_id"))
        payload["html_url"] = response.get("html_url")
    return payload, None


def _cmd_evidence_verify(args: argparse.Namespace) -> int:
    try:
        config = cfg.load_config(args.path)
    except FileNotFoundError:
        print(f"no such config: {args.path}", file=sys.stderr)
        return 1
    except cfg.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    config = _effective_base_config(config, args.pr, args.root)

    try:
        artifacts = _load_evidence_artifacts(args, config)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    changed_files = artifacts["changed_files"]
    artifacts_patches = artifacts.get("patches")
    tier = (
        classify.tier_for_files(
            changed_files,
            tier3_globs=config.knobs.tier3_globs,
            docs_globs=config.knobs.docs_gate_paths,
            allowlist_globs=config.knobs.docs_only_allowlist,
            patches=artifacts_patches,
        )
        if changed_files
        else None
    )
    # Loaded before the contract, not after it: `run_context.jury_panel` is what pins the
    # required evidence to the panel decision this pull request was *shipped* under (#1066).
    try:
        ledger_record = _evidence_ledger_record(args, config)
    except ledger.LedgerError as exc:
        print(f"invalid run ledger: {exc}", file=sys.stderr)
        return 1
    review_contract = ship.resolve_review_contract(
        tier=tier,
        reviewer_override=args.reviewers,
        review_comments=args.review_comments,
        gates=config.gates,
        policy_pack=config.policy_pack,
        jury=args.jury,
        no_jury=args.no_jury,
        jury_advisory=args.jury_advisory,
        # The same team `keel ship` resolved. Without it a `review.by_tier."3": jury`
        # project fails its own gate forever: ship publishes zero reviewer slots and
        # this side demands review-verdict-1..3.
        assignment=_review_assignment(
            config,
            args,
            tier=tier,
            # …and the same *panel decision* it resolved that team under. This surface
            # verifies; it does not dispatch. Re-probing here answers "could this runner
            # convene a panel", which silently rewrites the contract of a change juried
            # somewhere else.
            pinned=_shipped_jury_availability(artifacts, ledger_record),
        ),
        # `or None` keeps the knob tri-state: an unset knob and an unset flag leave the
        # claim unmade, while --require-distinct-vendors forces it on.
        require_distinct_vendors=(
            True
            if args.require_distinct_vendors
            else config.knobs.evidence_require_distinct_vendors
        ),
        # An explicit --jury-vendors wins; otherwise take the count a posted jury
        # verdict declared, so the downgrade works unattended in CI where neither
        # the ledger nor the jury artifact under .keel/state/ is readable.
        jury_participating_vendors=(
            args.jury_vendors
            if args.jury_vendors is not None
            else evidence.jury_participating_vendors(
                artifacts["pr_comments"],
                artifacts["pr_reviews"],
                head_sha=artifacts["head_sha"],
                covered_heads=artifacts.get("covered_heads", ()),
            )
        ),
        # The panel size the posted jury verdict declared. On a tier whose panel *is*
        # the review this is the required verdict count, and it travels on the comment
        # for the same reason the vendor count does: nothing under .keel/state/ is
        # readable from a hosted runner (#1015).
        jury_panel_size=evidence.jury_panel_size(
            artifacts["pr_comments"],
            artifacts["pr_reviews"],
            head_sha=artifacts["head_sha"],
            covered_heads=artifacts.get("covered_heads", ()),
        ),
    )
    gate_label = args.gate_label or config.knobs.evidence_gate_label
    waiver_label = args.waiver_label or evidence.DEFAULT_WAIVER_LABEL
    gate = evidence.gate_decision(
        artifacts["pr_labels"],
        gate_label,
        waiver_label=waiver_label,
        head_ref=artifacts.get("head_ref"),
        pr_comments=artifacts["pr_comments"],
        pr_reviews=artifacts["pr_reviews"],
        # This PR's own ship_run record is ship provenance (signal 7 in evidence.md).
        # It was loaded above and never handed over, so the signal could not fire
        # (docs audit 2026-09-29).
        ledger_records=_ship_run_records(ledger_record),
    )
    enforced = gate["enforced"]
    report = evidence.verify(
        review_contract,
        pr_comments=artifacts["pr_comments"],
        issue_comments=artifacts["issue_comments"],
        pr_reviews=artifacts["pr_reviews"],
        pr_body=artifacts["pr_body"],
        pr_title=artifacts.get("pr_title", ""),
        pr_labels=artifacts["pr_labels"],
        head_sha=artifacts["head_sha"],
        covered_heads=artifacts.get("covered_heads", ()),
        ledger_record=ledger_record,
        dry_run=args.dry_run,
        enforced=enforced,
        deferrals=tuple(args.deferral or ()),
        phase=args.phase,
        require_armed=args.require_armed,
        waived=bool(gate.get("waived")),
    )
    payload = {
        "contract": evidence.contract_as_dict(
            review_contract,
            dry_run=args.dry_run,
            enforced=enforced,
            deferrals=tuple(args.deferral or ()),
            phase=args.phase,
        ),
        "gate_label": gate_label,
        "waiver_label": waiver_label,
        "gate": gate,
        "enforced": enforced,
        "pr_labels": artifacts["pr_labels"],
        "pull_request": args.pr,
        "issue": artifacts["issue"],
        "head_ref": artifacts.get("head_ref"),
        "head_sha": artifacts["head_sha"],
        "changed_files": artifacts["changed_files"],
        "verification": report,
    }
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"keel evidence-verify — {report['status']}  PR #{args.pr}")
        print(f"  issue         : {artifacts['issue'] or 'not resolved'}")
        print(f"  dry-run       : {str(args.dry_run).lower()}")
        print(f"  phase         : {args.phase}")
        if not enforced:
            print(f"  enforced      : false ({gate['reason']})")
            print("  required      : 0")
            if gate.get("waived"):
                print("  note          : evidence gate disarmed by operator waiver label")
            else:
                print("  note          : evidence gate not enforced; no ship provenance detected")
            # An unarmed gate checked nothing, so --require-armed refuses to call that
            # a pass; the waiver label stays the deliberate, operator-signed way out.
            if report["status"] != "pass":
                print("  FAIL  gate-unarmed")
                return 1
            return 0
        print(f"  enforced      : true ({gate['reason']})")
        print(f"  required      : {report['required_count']}")
        if report["missing"]:
            print(f"  missing       : {', '.join(report['missing'])}")
        for result in report["results"]:
            if result["ok"]:
                state = "ok"
            elif report["status"] == "waiting":
                state = "WAIT"
            else:
                state = "FAIL"
            suffix = " (deferred)" if result["deferred"] else ""
            print(f"  {state:>4}  {result['id']}{suffix}")
        for finding in report.get("findings", []):
            severity = "FAIL" if finding.get("severity") == "major" else "WARN"
            print(f"  {severity:>4}  {finding['id']}: {finding['message']}")
        for note in report.get("notes") or []:
            print(f"  NOTE  {note['id']}: {note['message']}")
    if report["status"] == "pass":
        return 0
    if report["status"] == "waiting":
        return 2
    return 1


def _overtaking_prs(
    args: argparse.Namespace, timing: dict, *, rest: bool = False
) -> tuple[dict, bool]:
    """Paths changed by a PR merged after ``args.pr`` branched, and whether that
    list is complete (#561).

    The window is (branch point, this merge). A pull request merged inside it landed
    work the branch does not contain, so a squash of that branch can undo it — which
    is precisely how #543 reverted #550 while every gate stayed green.

    Returns ``(overtaken, complete)``. ``or []`` here meant a rate-limited ``gh``
    produced "no overtaking pull requests", which reads downstream as ``clean`` —
    a pass for a question the check never got to ask (#933).

    Partial results are kept rather than discarded. Aborting on the first unreadable
    pull request would throw away collisions already found, downgrading a named
    ``drift`` to an anonymous ``unknown`` because some *unrelated* PR in the window
    was rate-limited. A collision found is a collision; incompleteness cannot unmake
    it. Incompleteness only matters when nothing was found, and the caller decides
    that — which is the same rule ``judge_pins`` applies to unreachable repositories
    in ``tests/test_action_pins.py``.
    """
    reader = github.rest_prs_merged_between if rest else github.prs_merged_between
    others = reader(timing["base"], timing["branched_at"], timing["merged_at"], cwd=args.root)
    if others is None:
        return {}, False
    overtaken: dict[str, list[int]] = {}
    complete = True
    for number in others:
        if number == args.pr:
            continue
        files = (
            github.rest_pr_files(number, cwd=args.root)
            if rest
            else github.pr_files(number, cwd=args.root)
        )
        if files is None:
            complete = False
            continue
        for path in dict.fromkeys(files):
            overtaken.setdefault(path, []).append(number)
    return overtaken, complete


#: The two transports `keel merge` and `keel verify-merge` can read GitHub through.
TRANSPORT_GRAPHQL = "gh-graphql"
TRANSPORT_REST = "gh-rest"
#: What `--transport` accepts. `auto` probes once per run; the other two force.
_TRANSPORT_CHOICES = ("auto", "graphql", "rest")


def _merge_drift_report(args: argparse.Namespace, *, transport: str | None = None) -> dict:
    """Build the merge-drift report for ``args.pr``; pure judgement over GitHub reads.

    Extracted so the check has two callers instead of one: the ``verify-merge``
    subcommand, and ``keel merge`` itself once the merge lands (#934). It had been
    documented as running after s10 since #561 and was wired to nothing — the
    reason a stale-base squash reverted #811 on main and went unnoticed for six
    days. A sentence in an adapter prompt is not a gate.

    Never raises: every failure to read becomes ``unknown``/``incomplete`` inside
    the report, so a caller running this *after* an irreversible merge still gets
    an answer it can print rather than a traceback over a landed commit.
    """
    transport, timing = _pr_timing(args, transport)
    rest = transport == TRANSPORT_REST
    merge_sha = getattr(args, "merge_sha", None) or (timing or {}).get("merge_commit")
    if not merge_sha or not timing:
        report = mergeverify.verify_merge(None)
        report["reason"] = (
            f"pull request #{args.pr} has no merge commit yet, or gh could not be asked"
        )
    else:
        # Every read this check depends on, gathered before any of them is judged.
        # A missing input silently downgrades a real check into a weaker one that
        # still prints `clean`: the drift signal needs the overtaking set, and the
        # out-of-scope signal needs the PR's own file list (#933).
        # `commit_files` is already REST (`gh api …/commits/<sha>`), so it is the one
        # read that needed nothing done to it.
        landed = github.commit_files(merge_sha, cwd=args.root)
        overtaken, overtaken_complete = _overtaking_prs(args, timing, rest=rest)
        intended = (
            github.rest_pr_files(args.pr, cwd=args.root)
            if rest
            else github.pr_files(args.pr, cwd=args.root)
        )
        # Each input answers a specific question, so an unreadable one leaves that
        # question open rather than the whole report meaningless. Saying "no
        # conclusion about drift is possible" when only the PR's own file list was
        # missing is simply false — drift was checked, and found nothing.
        unreadable = [
            (name, question)
            for name, question, ok in (
                ("the merge commit's file list", None, landed is not None),
                (
                    "the pull requests merged alongside this one",
                    "drift",
                    overtaken_complete,
                ),
                ("this pull request's own file list", "scope", intended is not None),
            )
            if not ok
        ]
        landed_set = {p.strip() for p in (landed or []) if p.strip()}
        shared = {p.strip(): prs for p, prs in overtaken.items() if p.strip() in landed_set}
        shared_prs = sorted({pr for prs in shared.values() for pr in prs})
        added_by_pr = {pr: github.pr_added_lines(pr, cwd=args.root) for pr in shared_prs}
        parent_contents = {
            path: github.commit_file_content(f"{merge_sha}~1", path, cwd=args.root)
            for path in sorted(shared)
        }
        merged_contents = {
            path: github.commit_file_content(merge_sha, path, cwd=args.root)
            for path in sorted(shared)
        }
        report = mergeverify.verify_merge(
            landed,
            overtaken=overtaken,
            intended=intended,
            added_by_pr=added_by_pr,
            parent_contents=parent_contents,
            merged_contents=merged_contents,
        )
        if unreadable:
            note = "could not read " + ", ".join(name for name, _ in unreadable)
            if report["status"] in ("drift", "out-of-scope"):
                # A finding is an answer, and incompleteness cannot unmake it.
                # Replacing the report here would reset `unexpected` and
                # `landed_count` to empty — deleting the evidence the operator
                # needs — because some *other* read failed. Same rule the drift
                # arm gets, and the same rule `judge_pins` applies to unreachable
                # repositories: keep what was found, say what was missed.
                report["reason"] = f"{report['reason']} — {note}, so other checks are incomplete"
                report["incomplete"] = True
            else:
                questions = [q for _, q in unreadable if q]
                # A missing merge-commit file list takes every question with it,
                # so it is recorded as `None` rather than as one more open item.
                unanswered = (
                    " and ".join(dict.fromkeys(questions))
                    if len(questions) == len(unreadable)
                    else "nothing"
                )
                report = mergeverify.verify_merge(None)
                report["reason"] = f"{note} from GitHub, so " + (
                    f"{unanswered} could not be checked"
                    if unanswered != "nothing"
                    else "nothing could be checked"
                )
    report["pull_request"] = args.pr
    report["merge_commit"] = merge_sha
    # Recorded beside the verdict, not only in the merge payload: the drift check runs
    # on its own too, and which wire answered it is part of reading the answer.
    report["transport"] = transport
    return report


def _cmd_verify_merge(args: argparse.Namespace) -> int:
    """Did the merge apply what was reviewed? (#561)

    `keel merge` proves the merge succeeded. This proves it applied the reviewed
    diff and nothing else — the gap a squash over an `update-branch` merge commit
    fell through twice in one day, silently reverting unrelated merged work while
    the suite stayed green because the reverted state was internally consistent.
    """
    try:
        config = cfg.load_config(args.path)
    except FileNotFoundError:
        print(f"no such config: {args.path}", file=sys.stderr)
        return 1
    except cfg.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    del config  # loaded to validate the project; this check reads only GitHub

    report = _merge_drift_report(args)
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(mergeverify.render(report))
    # Three exit codes. 1 is the loud drift case; 2 is "could not look" — the same
    # shape as `keel evidence-verify`'s 2, though not the same meaning: there it is
    # `waiting`, a state that resolves on its own; here it is a read that failed.
    # `unknown` used to exit 0 on the reasoning that not
    # looking is not evidence of a revert — true of the *verdict*, but a caller
    # wiring this in after s10 reads the exit code, and 0 there is a pass this
    # command never earned. `out-of-scope` keeps exiting 0: it is a real answer to
    # the question asked, and usually an identical change already on the base.
    if mergeverify.is_drift(report):
        return 1
    # `incomplete` too, not just `unknown`. A kept `out-of-scope` finding answers
    # the *scope* question; it says nothing about drift, and when the overtaking
    # list could not be read, drift is exactly what went unchecked. Exiting 0
    # there would mean the same unreadable input blocks a clean merge at 2 and
    # waves through one that also has a second, weaker problem — this issue's own
    # defect, inverted.
    return 2 if report.get("status") == "unknown" or report.get("incomplete") else 0


def _cmd_scope_verify(args: argparse.Namespace) -> int:
    try:
        config = cfg.load_config(args.path)
    except FileNotFoundError:
        print(f"no such config: {args.path}", file=sys.stderr)
        return 1
    except cfg.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        artifacts = _load_evidence_artifacts(args, config)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    try:
        record = _scope_ledger_record(args, config)
    except ledger.LedgerError as exc:
        print(f"invalid run ledger: {exc}", file=sys.stderr)
        return 1
    declared = ledger.declared_files_for_record(record) if record is not None else None
    report = scope.verify(
        declared,
        list(artifacts["changed_files"]),
        docs_globs=config.knobs.docs_gate_paths,
        deferrals=tuple(args.deferral or ()),
    )
    payload = {
        "schema_version": scope.SCHEMA_VERSION,
        "pull_request": args.pr,
        "head_sha": artifacts["head_sha"],
        "changed_files": artifacts["changed_files"],
        "deferrals": list(args.deferral or ()),
        "verification": report,
    }
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"keel scope-verify — {report['status']}  PR #{args.pr}")
        if report["advisory"]:
            print(f"  note          : {report['note']}")
            return 0
        print(f"  declared      : {len(report['declared'])} file(s)")
        print(f"  in-scope      : {len(report['in_scope'])} file(s)")
        if report["docs_exempt"]:
            print(f"  docs-exempt   : {', '.join(report['docs_exempt'])}")
        if report["scope_creep"]:
            print(f"  scope-creep   : {', '.join(report['scope_creep'])}")
        if report["note"]:
            print(f"  note          : {report['note']}")
    return 0 if report["status"] == "pass" else 1


def _cmd_verify_branch(args: argparse.Namespace) -> int:
    try:
        config = cfg.load_config(args.path)
    except FileNotFoundError:
        print(f"no such config: {args.path}", file=sys.stderr)
        return 1
    except cfg.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    base_branch = config.base_branch
    try:
        facts = _gather_branch_facts(args, base_branch)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    report = branchscope.verify(
        base_branch=base_branch,
        head_sha=facts["head_sha"],
        merge_base_sha=facts["merge_base_sha"],
        base_tip_sha=facts["base_tip_sha"],
        base_distance=facts["base_distance"],
        worktree_path=facts["worktree_path"],
        repo_root=facts["repo_root"],
        is_linked_worktree=facts["is_linked_worktree"],
        tolerance=args.tolerance,
        allow_stale_base=args.allow_stale_base,
    )
    payload = {
        "schema_version": branchscope.SCHEMA_VERSION,
        "pull_request": args.pr,
        "head_ref": facts["head_ref"],
        "verification": report,
    }
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"keel verify-branch — {report['status']}  PR #{args.pr}")
        print(f"  base          : {_remote_base_ref(base_branch)}")
        print(f"  verdict       : {report['verdict']}")
        ancestry = report["ancestry"]
        if ancestry["base_distance"] is not None:
            print(
                f"  base-distance : {ancestry['base_distance']} (tolerance {report['tolerance']})"
            )
        isolation = report["isolation"]
        print(f"  isolation     : {isolation['verdict']}")
        if report["note"]:
            print(f"  note          : {report['note']}")
    return 0 if report["status"] == "pass" else 1


def _gather_branch_facts(args: argparse.Namespace, base_branch: str) -> dict[str, object]:
    """Collect the git/gh facts the pure branch verdict needs.

    Offline fixtures (``--head-sha``, ``--base-tip-sha``, ``--merge-base-sha``,
    ``--base-distance``, ``--worktree-path``/``--repo-root``/``--linked-worktree``)
    short-circuit every live call so the gather path is deterministic in tests; a
    live run resolves the PR head via ``gh`` and the ancestry/worktree facts via
    the thin ``git`` wrappers, fail-soft (a missing fact becomes ``None`` and the
    pure layer skips that check rather than hard-blocking).
    """
    head_sha = args.head_sha
    head_ref = args.head_ref
    if head_sha is None and not args.offline:
        owner_repo = _owner_repo_from_args(args)
        pr = _gh_json(["repos", owner_repo, "pulls", str(args.pr)], cwd=args.root)
        head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
        head_sha = head.get("sha") if isinstance(head.get("sha"), str) else None
        head_ref = head.get("ref") if isinstance(head.get("ref"), str) else head_ref

    base_tip_sha = args.base_tip_sha
    merge_base_sha = args.merge_base_sha
    base_distance = args.base_distance
    if not args.offline:
        if base_tip_sha is None:
            # **The remote ref or nothing**, never `_ship_base_ref`: the name is shared,
            # the fallback is not. `docs/keel/cli.md` and `branchscope._check_ancestry`
            # both promise that a fact which cannot be resolved becomes `None` and the
            # check is skipped as advisory. Falling back to the local branch would answer
            # the ancestry question against a ref that may be days behind while the summary
            # still printed `origin/<base>` — a pass reported for an origin nobody observed.
            # Resolved here, not hoisted: a caller supplying `--base-tip-sha` wants no live
            # call, and hoisting turned that documented short-circuit into one lookup.
            # Exact, not `rev-parse`: a missing tracking ref would let a local branch
            # literally named `refs/remotes/origin/<base>` answer for it (#1223).
            base_tip_sha = git.resolve_ref(_remote_base_ref(base_branch), cwd=args.root)
        if merge_base_sha is None and head_sha is not None and base_tip_sha is not None:
            merge_base_sha = git.merge_base(head_sha, base_tip_sha, cwd=args.root)
        if base_distance is None and merge_base_sha is not None and base_tip_sha is not None:
            base_distance = git.rev_count(merge_base_sha, base_tip_sha, cwd=args.root)

    worktree_path = args.worktree_path
    repo_root = args.repo_root
    is_linked_worktree = _linked_flag(args.linked_worktree)
    if not args.offline and head_ref is not None:
        local = _local_worktree_facts(head_ref, cwd=args.root)
        if local is not None:
            worktree_path = worktree_path or local["worktree_path"]
            repo_root = repo_root or local["repo_root"]
            if is_linked_worktree is None:
                is_linked_worktree = local["is_linked_worktree"]
    return {
        "head_sha": head_sha,
        "head_ref": head_ref,
        "base_tip_sha": base_tip_sha,
        "merge_base_sha": merge_base_sha,
        "base_distance": base_distance,
        "worktree_path": worktree_path,
        "repo_root": repo_root,
        "is_linked_worktree": is_linked_worktree,
    }


def _owner_repo_from_args(args: argparse.Namespace) -> str:
    config = cfg.load_config(args.path)
    return _owner_repo(config)


def _linked_flag(value: str | None) -> bool | None:
    if value is None:
        return None
    return value == "true"


def _local_worktree_facts(branch: str, *, cwd: str) -> dict[str, object] | None:
    """Locate ``branch``'s checkout in ``git worktree list --porcelain`` (fail-soft).

    Returns the worktree path, the repo root (the first/primary worktree), and
    whether the branch lives in a *linked* (non-primary) worktree — or ``None``
    when the listing fails or the branch is not checked out locally (CI/PR-only).
    """
    listed = git.worktree_list(cwd=cwd)
    if not listed.ok:
        return None
    entries = _parse_worktree_porcelain(listed.stdout)
    if not entries:
        return None
    repo_root = entries[0]["path"]
    for index, entry in enumerate(entries):
        if entry["branch"] == branch:
            return {
                "worktree_path": entry["path"],
                "repo_root": repo_root,
                "is_linked_worktree": index > 0,
            }
    return None


def _parse_worktree_porcelain(output: str) -> list[dict[str, str | None]]:
    """Parse ``git worktree list --porcelain`` into ``{path, branch}`` blocks."""
    entries: list[dict[str, str | None]] = []
    current: dict[str, str | None] | None = None
    for line in output.splitlines():
        if line.startswith("worktree "):
            current = {"path": line[len("worktree ") :], "branch": None}
            entries.append(current)
        elif line.startswith("branch ") and current is not None:
            ref = line[len("branch ") :]
            current["branch"] = ref[len("refs/heads/") :] if ref.startswith("refs/heads/") else ref
    return entries


def _scope_ledger_record(
    args: argparse.Namespace,
    config: cfg.ProjectConfig,
) -> dict[str, object] | None:
    """Load the latest ship_run ledger record for the PR under scope-verify.

    Reads the run ledger (offline fixture via ``--ledger-jsonl`` or the configured
    path under ``--root``) and returns the most recent matching ship_run record,
    or ``None`` when no record matches — the advisory back-compat path.
    """
    fixture = getattr(args, "ledger_jsonl", None)
    if fixture is not None:
        records = ledger.parse_records(
            Path(fixture).read_text(encoding="utf-8"), warn=_ledger_warning
        )
    else:
        records = ledger.read_records(ledger.resolve_path(args.root, config), warn=_ledger_warning)
    return ledger.latest_ship_run_for_pr(records, args.pr)


def _cmd_status(args: argparse.Namespace) -> int:
    try:
        config = cfg.load_config(args.path)
    except FileNotFoundError:
        print(f"no such config: {args.path}", file=sys.stderr)
        return 1
    except cfg.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    checkpoint_path = checkpoint.resolve_path(args.root, config)
    ledger_path = ledger.resolve_path(args.root, config)
    try:
        checkpoint_record = checkpoint.read_checkpoint(checkpoint_path)
    except checkpoint.CheckpointError as exc:
        print(f"invalid checkpoint {checkpoint_path}: {exc}", file=sys.stderr)
        return 1
    try:
        ledger_records = ledger.read_records(ledger_path, warn=_ledger_warning)
    except ledger.LedgerError as exc:
        print(f"invalid ledger {ledger_path}: {exc}", file=sys.stderr)
        return 1
    snapshot = status.build_status_snapshot(
        config=config,
        checkpoint_record=checkpoint_record,
        ledger_records=ledger_records,
        live_branches=list(args.live_branch),
        live_pull_requests=list(args.live_pr),
    )
    payload = {
        "contract": status.status_contract_as_dict(config),
        "checkpoint_path": str(checkpoint_path),
        "ledger_path": str(ledger_path),
        "snapshot": snapshot,
    }
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(status.render_status(snapshot))
    return 0


def _cmd_checkpoint(args: argparse.Namespace) -> int:
    try:
        config = cfg.load_config(args.path)
    except FileNotFoundError:
        print(f"no such config: {args.path}", file=sys.stderr)
        return 1
    except cfg.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    contract = checkpoint.checkpoint_contract_as_dict(config)
    path = checkpoint.resolve_path(args.root, config)
    if args.write:
        try:
            record = checkpoint.build_checkpoint_record(
                run_id=args.run_id,
                command=args.checkpoint_command_name,
                current_step=args.step,
                base_branch=config.base_branch,
                target=args.target,
                issue_queue=args.issue_queue,
                active_issue=args.active_issue,
                branch=args.branch,
                worktree=args.worktree,
                pull_request=args.pull_request,
                head_sha=args.head_sha,
                completed_steps=args.completed_step,
                last_gate=args.last_gate,
                last_review=args.last_review,
                last_check=args.last_check,
                jury_mode=args.jury_mode,
                merge_state=args.merge_state,
                capture_state=args.capture_state,
                close_state=args.close_state,
                stop_reason=args.stop_reason,
            )
            checkpoint.write_checkpoint(path, record)
        except checkpoint.CheckpointError as exc:
            print(str(exc), file=sys.stderr)
            return 1
    else:
        try:
            record = checkpoint.read_checkpoint(path)
        except checkpoint.CheckpointError as exc:
            print(f"invalid checkpoint {path}: {exc}", file=sys.stderr)
            return 1
    payload = {
        "contract": contract,
        "path": str(path),
        "status": "present" if record is not None else "missing",
        "checkpoint": record,
    }
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"keel checkpoint — {payload['status']}  {path}")
        print(f"  schema        : {contract['schema_version']}")
        if record:
            print(f"  run           : {record['run_id']}")
            print(f"  step          : {record['position']['current_step']}")
            print(f"  safe boundary : {record['resume']['safe_boundary']}")
    return 0


def _cmd_activity(args: argparse.Namespace) -> int:
    """Read / write / finish / clear an additive command-activity record."""
    try:
        config = cfg.load_config(args.path)
    except FileNotFoundError:
        print(f"no such config: {args.path}", file=sys.stderr)
        return 1
    except cfg.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        if args.write:
            path = activity.record_path(args.root, config, args.run_id)
            record = activity.build_activity_record(
                command=args.activity_command_name,
                run_id=args.run_id,
                phase=args.phase,
                status=args.status,
                verdict=args.verdict,
                issue=args.issue,
                pr=args.pull_request,
                note=args.note,
                host=args.host,
                agent=args.agent,
                model=args.model,
                effort=args.effort,
            )
            with activity.record_lock(_lock_root(args.root), path, owner="activity-write"):
                existing = _readable_activity(path)
                record = activity.carry_identity(record, existing)
                if "host" not in record and (detected := _detect_host()):
                    record["host"] = detected  # only when neither the flag nor the record has one
                record = activity.carry_usage(record, existing)
                activity.write_activity(path, record)
            _emit_activity(args, [record], path=str(path))
            return 0
        if args.done:
            path = activity.record_path(args.root, config, args.run_id)
            with activity.record_lock(_lock_root(args.root), path, owner="activity-done"):
                record = activity.read_activity(path)
                if record is None:
                    print(f"no activity record for run {args.run_id}", file=sys.stderr)
                    return 1
                record["status"] = "done"
                activity.write_activity(path, record)
            _emit_activity(args, [record], path=str(path))
            return 0
        if args.clear:
            path = activity.record_path(args.root, config, args.run_id)
            removed = activity.remove_activity(path)
            _emit_activity(args, [], path=str(path), removed=removed)
            return 0
        records = activity.read_all_activity(activity.resolve_dir(args.root, config))
        _emit_activity(args, records, path=str(activity.resolve_dir(args.root, config)))
        return 0
    except activity.ActivityError as exc:
        print(str(exc), file=sys.stderr)
        return 1


def _detect_host() -> str | None:
    """The host driving this process, when the environment says so reliably.

    Claude Code sets ``CLAUDECODE=1`` in the shells it spawns. No other host is claimed:
    none has a documented marker this code can justify, so they stay unset unless the
    caller passes ``--host``.
    """
    return "Claude Code" if os.environ.get("CLAUDECODE") == "1" else None


def _readable_activity(path: Path) -> dict | None:
    """The record at ``path``, or ``None`` when there is none or it cannot be parsed.

    ``--write`` has always replaced a malformed record rather than refusing to; reading it
    first, to keep its delegate counts (#1373), must not change that.
    """
    try:
        return activity.read_activity(path)
    except (activity.ActivityError, OSError):
        return None


def _emit_activity(args, records, *, path, removed=None):
    """Render activity output (JSON or a short line)."""
    if args.json:
        print(
            json.dumps(
                {
                    "contract": activity.activity_contract_as_dict(),
                    "path": path,
                    "removed": removed,
                    "activity": records,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return
    if removed is not None:
        print(f"keel activity — {'cleared' if removed else 'nothing to clear'}  {path}")
        return
    print(f"keel activity — {len(records)} record(s)  {path}")
    for record in records:
        print(
            f"  {record['command']:14} {record['run_id']:18} "
            f"{record['phase']:12} {record['status']}"
        )


def _cmd_scratch_dir(args: argparse.Namespace) -> int:
    """Print the keel-owned scratch dir, creating it (and the gitignore) by default.

    Adapters wire this as ``SCRATCH=$(keel scratch-dir)`` so every transient
    artifact (PR diffs, issue dumps, draft prose) lands under ``.keel/scratch``
    instead of the consumer's checkout.

    A root it cannot create the directory under is a one-line error and exit 1, not a
    traceback: the caller is a ``$(…)`` substitution, so what it needs is an empty
    stdout, a non-zero exit and one readable reason (docs audit 2026-09-29).
    """
    try:
        scratch = workspace.scratch_dir(args.root, create=args.create)
    except OSError as exc:
        print(f"keel scratch-dir: cannot create the scratch dir: {exc}", file=sys.stderr)
        return 1
    print(scratch)
    return 0


# Default activity records kept by `keel gc` — enough recent runs for the live
# board to stay useful while bounding unbounded growth.
DEFAULT_GC_KEEP_ACTIVITY = 50


def _cmd_gc(args: argparse.Namespace) -> int:
    """Reclaim disposable runtime artifacts: empty scratch, prune old activity.

    Single, auditable entry point for taking out keel's own trash. The run
    ledger, checkpoint, and locks are durable / self-bounded and are never
    touched. Fail-soft: a failure on one tree degrades to a no-op and the other
    still runs; the command never aborts a caller.
    """
    try:
        config = cfg.load_config(args.path)
    except FileNotFoundError:
        print(f"no such config: {args.path}", file=sys.stderr)
        return 1
    except cfg.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    scratch_removed: list[str] = []
    activity_removed: list[str] = []
    degraded: list[str] = []

    if args.scratch:
        try:
            if args.dry_run:
                scratch_removed = workspace.scratch_entries(args.root)
            else:
                scratch_removed = workspace.clean_scratch(args.root)
        except OSError as exc:  # fail-soft: never abort the caller
            degraded.append(f"scratch: {exc}")

    if args.activity:
        try:
            activity_dir = activity.resolve_dir(args.root, config)
            if args.dry_run:
                activity_removed = workspace.activity_prune_plan(
                    activity_dir, keep_last=args.keep_activity
                )
            else:
                activity_removed = workspace.prune_activity(
                    activity_dir, keep_last=args.keep_activity
                )
        except (OSError, activity.ActivityError) as exc:  # fail-soft
            degraded.append(f"activity: {exc}")

    if args.json:
        print(
            json.dumps(
                {
                    "dry_run": args.dry_run,
                    "scratch_removed": scratch_removed,
                    "activity_removed": activity_removed,
                    "keep_activity": args.keep_activity,
                    "degraded": degraded,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0

    verb = "would remove" if args.dry_run else "removed"
    print(f"keel gc — {args.path}")
    if args.scratch:
        plural = "y" if len(scratch_removed) == 1 else "ies"
        print(f"  scratch   : {verb} {len(scratch_removed)} entr{plural}")
    if args.activity:
        print(
            f"  activity  : {verb} {len(activity_removed)} record(s) "
            f"(kept newest {args.keep_activity})"
        )
    for note in degraded:
        print(f"  ! degraded: {note}", file=sys.stderr)
    return 0


def _observe_live_state(args: argparse.Namespace, record: dict | None) -> dict:
    """Resolve the live PR / worktree / head state ``resume`` reconciles against.

    Core used to be *told* this and never looked (#635): the flags defaulted to
    ``unknown``, so every ambiguous outcome required the agent to volunteer the damning
    state, and a checkpoint pointing at a deleted PR resumed as ``pr-open``. Now keel
    observes by default and the flags become an explicit override for offline and
    fixture use, with ``--no-observe`` to opt out entirely.

    Unreadable is **unknown**, never ``missing``: failing to reach ``gh`` is a fact
    about the runner, and reading it as a fact about the PR is the confusion #675 fixed
    in the CI gate. The worktree probe is a local ``isdir`` and has no such ambiguity.
    """
    supplied_pr = getattr(args, "live_pr_state", None)
    supplied_wt = getattr(args, "live_worktree_state", None)
    observed: dict = {
        "pr": supplied_pr or "unknown",
        "worktree": supplied_wt or "unknown",
        "head_sha": None,
    }
    if getattr(args, "no_observe", False) or not isinstance(record, dict):
        return observed
    identifiers = record.get("identifiers")
    identifiers = identifiers if isinstance(identifiers, dict) else {}

    if supplied_pr is None and identifiers.get("pull_request"):
        state = github.pr_state(identifiers["pull_request"], cwd=args.root)
        observed["pr"] = state or "unknown"
    if supplied_wt is None and identifiers.get("worktree"):
        observed["worktree"] = (
            "present" if os.path.isdir(str(identifiers["worktree"])) else "missing"
        )
    if identifiers.get("branch"):
        # Read the head from the recorded worktree when it still exists — a resume run
        # from the main checkout would otherwise compare against the wrong branch.
        cwd = str(identifiers["worktree"]) if observed["worktree"] == "present" else args.root
        observed["head_sha"] = git.rev_parse(str(identifiers["branch"]), cwd=cwd)
    return observed


def _cmd_resume(args: argparse.Namespace) -> int:
    try:
        config = cfg.load_config(args.path)
    except FileNotFoundError:
        print(f"no such config: {args.path}", file=sys.stderr)
        return 1
    except cfg.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    contract = checkpoint.checkpoint_contract_as_dict(config)
    path = checkpoint.resolve_path(args.root, config)
    try:
        record = checkpoint.read_checkpoint(path)
        observed = _observe_live_state(args, record)
        plan = checkpoint.resume_plan_as_dict(
            record,
            live_pr_state=observed["pr"],
            live_worktree_state=observed["worktree"],
            live_head_sha=observed["head_sha"],
        )
    except checkpoint.CheckpointError as exc:
        print(f"invalid checkpoint {path}: {exc}", file=sys.stderr)
        return 1
    payload = {
        "contract": contract,
        "path": str(path),
        "resume_plan": plan,
    }
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"keel resume — {plan['status']}  {path}")
        print(f"  can resume    : {str(plan['can_resume']).lower()}")
        print(f"  next step     : {plan['next_step'] or '-'}")
        print(f"  action        : {plan['resume_action'] or '-'}")
        print(f"  reason        : {plan['reason']}")
        for warning in plan["warnings"]:
            print(f"  warning       : {warning}")
    return 0 if plan["status"] != "ambiguous" else 1


def _cmd_standalone(args: argparse.Namespace) -> int:
    return standalone.cmd_standalone(args)


def _standalone_target(args: argparse.Namespace) -> str | None:
    return standalone._standalone_target(args)


def _issue_labels(args: argparse.Namespace) -> tuple[str, ...]:
    return standalone._issue_labels(args)


def _lock_root(root: str | Path) -> Path:
    return Path(root) / ".keel" / "state" / "locks"


def _finish_merge(
    args: argparse.Namespace, payload: dict[str, object], reason: str, *, code: int
) -> int:
    payload["reason"] = reason
    payload["status"] = "pass" if code == 0 else "fail"
    sink = getattr(args, "merge_sink", None)
    if isinstance(sink, list):
        # `swarm-land` runs this very merge once per cluster and reports each in its own
        # output (#1287). `keel merge`'s parser sets no sink, so its output is unchanged.
        sink.append(payload)
        return code
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"keel merge — {payload['status']}  PR #{args.pr}")
        print(f"  reason : {reason}")
        lock_payload = payload.get("lock")
        if isinstance(lock_payload, dict):
            print(f"  lock   : {lock_payload.get('status')}")
        ci_payload = payload.get("ci")
        if isinstance(ci_payload, dict):
            print(f"  ci     : {ci_payload.get('state')}")
        transport = payload.get("transport")
        if transport == TRANSPORT_REST and getattr(args, "transport", "auto") == "auto":
            # Named only when it is the unusual one. A run that went over GraphQL went
            # the way every other run goes, and a line saying so on every merge is noise;
            # a run that fell back did so because this host cannot reach an endpoint, and
            # that is worth seeing without asking for `--json`.
            # Only `auto` learned that, by asking. A forced `--transport rest` never
            # probed, so saying so would state a fact the run did not establish.
            print(f"  transport: {transport} (GraphQL is unreachable from this host)")
        elif transport == TRANSPORT_REST:
            print(f"  transport: {transport}")
        evidence_payload = payload.get("evidence")
        if isinstance(evidence_payload, dict):
            verification = evidence_payload.get("verification")
            if isinstance(verification, dict):
                print(f"  evidence: {verification.get('status')}")
        gates_sha = payload.get("gates_sha")
        if isinstance(gates_sha, dict):
            if gates_sha.get("bypassed"):
                print("  gates-sha: bypassed (hotfix)")
            else:
                print(f"  gates-sha: {'matched' if gates_sha.get('matched') else 'no-match'}")
        justification = payload.get("hotfix_justification")
        if isinstance(justification, dict):
            detail = justification.get("rule_id") or justification.get("operator") or ""
            print(f"  hotfix : {justification.get('kind')} {detail}".rstrip())
        checkpoint_gate = payload.get("checkpoint_gate")
        if isinstance(checkpoint_gate, dict):
            detail = checkpoint_gate.get("operator") or checkpoint_gate.get("checkpoint_step") or ""
            print(f"  checkpoint: {checkpoint_gate.get('status')} {detail}".rstrip())
        verification = payload.get("merge_verification")
        if isinstance(verification, dict):
            # Printed in full on drift, not summarised to one word: the operator has
            # to know *which* pull request this merge may have written over, and
            # they have to know it now — the merge already landed.
            print(f"  drift  : {verification.get('status')}")
            if mergeverify.is_drift(verification):
                print(mergeverify.render(verification))
    return code


def _forced_transport(args: argparse.Namespace) -> str:
    """The transport to try first, from `--transport`. `auto` starts on GraphQL."""
    return TRANSPORT_REST if getattr(args, "transport", "auto") == "rest" else TRANSPORT_GRAPHQL


def _falls_back_to_rest(args: argparse.Namespace) -> bool:
    """Did a GraphQL read fail **because the endpoint is unreachable**? (#1175)

    Asked only after a read has already failed, and only under `--transport auto`.
    Probing first would put an extra API call on every merge on every host to answer a
    question nearly all of them answer the same way, and a host that can reach GraphQL
    must cost exactly what it cost before this existed.

    The probe is what makes the answer definite. A failed `gh pr view --json` says
    nothing on its own — no such pull request, no auth, a rate limit and a blocked
    endpoint all exit non-zero — and deciding between them by matching on `gh`'s
    wording is the kind of guess that silently re-routes a merge. `gh api graphql` with
    a trivial query asks the endpoint directly.

    The answer is a fact about the **host**, so it is asked once and then governs the
    merge as well as the reads. The merge is never the call that discovers it: by the
    time anything is written the transport is already fixed, so no pull request can be
    merged twice by being retried over a second wire.
    """
    return getattr(args, "transport", "auto") == "auto" and not github.graphql_available(
        cwd=args.root
    )


class _SnapshotFailed(Exception):
    """A snapshot read that failed, carrying the transport it failed **on**.

    The refusal is recorded with a transport, and the one the run started on is not
    always the one it ended on: a blocked endpoint moves the run to REST, and a REST
    read that then fails for its own reason was reported as `gh-graphql` — naming a
    wire the failing call never touched.
    """

    def __init__(self, transport: str, reason: str):
        super().__init__(reason)
        self.transport = transport


def _merge_snapshot_over_best_transport(args: argparse.Namespace) -> tuple[str, dict[str, object]]:
    """``(transport, snapshot)`` — GraphQL first, REST when the endpoint is blocked."""
    transport = _forced_transport(args)
    try:
        return transport, _merge_snapshot(args.pr, cwd=args.root, transport=transport)
    except ValueError as exc:
        if transport == TRANSPORT_REST or not _falls_back_to_rest(args):
            raise _SnapshotFailed(transport, str(exc)) from exc
    try:
        return TRANSPORT_REST, _merge_snapshot(args.pr, cwd=args.root, transport=TRANSPORT_REST)
    except ValueError as exc:
        raise _SnapshotFailed(TRANSPORT_REST, str(exc)) from exc


def _pr_timing(args: argparse.Namespace, transport: str | None) -> tuple[str, dict | None]:
    """The merge-window read, and the transport that produced it.

    ``verify-merge`` has no exception to catch — every failed read becomes ``unknown``
    inside the report on purpose — so an unreadable window is what stands in for "the
    read failed" here. It is also what a genuinely unmerged pull request looks like,
    which is why the probe and not the symptom decides.
    """
    if transport is None:
        transport = _forced_transport(args)
    reader = github.rest_pr_merge_window if transport == TRANSPORT_REST else github.pr_merge_window
    timing = reader(args.pr, cwd=args.root)
    if timing is None and transport == TRANSPORT_GRAPHQL and _falls_back_to_rest(args):
        return TRANSPORT_REST, github.rest_pr_merge_window(args.pr, cwd=args.root)
    return transport, timing


def _rest_snapshot(pr: int, *, cwd: str) -> dict[str, object]:
    """:func:`_merge_snapshot`'s three fields, read over REST.

    `mergeable_state` is REST's lower-case spelling of the same state machine
    `mergeStateStatus` reports, so upper-casing it *is* the translation — the caller
    compares against `CLEAN` / `HAS_HOOKS` / `UNKNOWN` and must keep comparing against
    exactly those. REST has no rollup field, so the rollup is assembled from the two
    endpoints that hold its halves and translated into the shape the reducer reads.
    """
    pull = github.rest_json(github.rest_pull(pr, cwd=cwd))
    if not isinstance(pull, dict):
        raise ValueError(f"unable to read PR merge snapshot: gh api pulls/{pr} returned no object")
    head = (pull.get("head") or {}) if isinstance(pull.get("head"), dict) else {}
    head_sha = head.get("sha")
    branch = head.get("ref")
    state = pull.get("mergeable_state")
    rollup: list[object] = []
    if isinstance(head_sha, str) and head_sha:
        checks = github.rest_json(github.rest_check_runs(head_sha, cwd=cwd))
        if checks is None:
            # **Fail closed.** An empty rollup means "no check has reported", which the
            # docs-only carve-out is allowed to merge through; a rollup that could not be
            # read means nothing of the kind. Collapsing the two would let an unreachable
            # endpoint stand in for a green head on any docs PR. The GraphQL path raises
            # here for the same reason — a failed `gh pr view` is not an empty rollup.
            raise ValueError(f"unable to read the check rollup for {head_sha}")
        statuses = github.rest_json(github.rest_commit_statuses(head_sha, cwd=cwd))
        if statuses is None:
            # The same rule as the check runs above, and for the same reason: a half of
            # the rollup that could not be read is not a half that is empty.
            raise ValueError(f"unable to read the commit statuses for {head_sha}")
        rollup = list(github.rest_rollup(checks, statuses))
    return {
        "head_sha": head_sha,
        "branch": branch,
        "merge_state": state.upper() if isinstance(state, str) and state else "UNKNOWN",
        "ci": _ci_rollup_state(rollup),
    }


def _merge_snapshot(pr: int, *, cwd: str, transport: str = TRANSPORT_GRAPHQL) -> dict[str, object]:
    if transport == TRANSPORT_REST:
        return _rest_snapshot(pr, cwd=cwd)
    result = github.pr_merge_snapshot(pr, cwd=cwd)
    if not result.ok:
        raise ValueError(f"unable to read PR merge snapshot: {result.output.strip()}")
    try:
        payload = json.loads(result.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise ValueError("PR merge snapshot was not JSON") from exc
    rollup = payload.get("statusCheckRollup")
    rollup = rollup if isinstance(rollup, list) else []
    return {
        "head_sha": payload.get("headRefOid"),
        "branch": payload.get("headRefName"),
        "merge_state": payload.get("mergeStateStatus") or "UNKNOWN",
        "ci": _ci_rollup_state(rollup),
    }


_PENDING_CHECK_STATES = {"EXPECTED", "PENDING", "QUEUED", "REQUESTED", "WAITING", "IN_PROGRESS"}


def _rollup_verdict(entry: dict) -> tuple[str, bool]:
    """``(conclusion, pending)`` for one rollup entry, whichever shape it arrived in.

    ``statusCheckRollup`` is a **union**. A ``CheckRun`` carries ``status`` and
    ``conclusion``; a ``StatusContext`` — a commit status, which is how non-Actions CI
    and most third-party integrations report — carries its whole verdict in ``state``:
    ``SUCCESS`` / ``FAILURE`` / ``ERROR`` / ``PENDING`` / ``EXPECTED``.

    Reading only the first pair meant a status arrived with no conclusion and no
    recognised pending status, so it was neither a failure nor in flight — and was
    therefore counted as a check that had *reported*. A **failing** Jenkins status scored
    the head ``pass`` and did not block the merge. The one repository this is measured on
    posts no commit statuses at all (29 check-runs, 0 statuses on `main` at `d432725`),
    which is why it stayed invisible here and not for a consumer.

    ``state`` is read only when neither of the other two is present, so a ``CheckRun``
    cannot be re-judged by a field it does not own.
    """
    conclusion = _upper_or_empty(entry.get("conclusion"))
    status = _upper_or_empty(entry.get("status"))
    if conclusion or status:
        return conclusion, not conclusion and status in _PENDING_CHECK_STATES
    state = _upper_or_empty(entry.get("state"))
    if state in _PENDING_CHECK_STATES:
        return "", True
    # An entry carrying none of the three keeps the behaviour it has always had: not a
    # failure, not pending, still a check that reported. Changing that is a separate
    # question about malformed payloads, not about commit statuses.
    return state, False


def _upper_or_empty(value: object) -> str:
    return value.upper() if isinstance(value, str) else ""


def _rollup_recency(entry: dict) -> tuple[bool, str]:
    """Sort key: a check genuinely still in flight is always a more recent
    attempt than any concluded entry for the same check — a new run cannot be
    queued before the previous one has concluded. Within the same
    pending-ness, compare by ``completedAt``/``startedAt``.

    "In flight" requires the entry's own ``status`` to be a recognized
    pending state, not merely an absent ``conclusion`` — a malformed or
    unexpected payload shape (no conclusion, no recognized status) falls
    back to plain timestamp comparison instead of unconditionally
    outranking a concluded entry, so a genuine stale failure can never be
    masked by an unrecognized shape.
    """
    _, pending = _rollup_verdict(entry)
    stamp = entry.get("completedAt") or entry.get("startedAt") or ""
    return (pending, stamp)


def _dedupe_rollup(rollup: list[object]) -> list[dict]:
    """Keep only the most recent entry per check identity (``context``/``name``).

    GitHub's ``statusCheckRollup`` retains every historical run of a check, not
    just the latest — a check that failed once and was later rerun to green
    still carries its old FAILURE conclusion in the list, and a freshly
    requeued rerun may carry no timestamp at all yet. Evaluating the raw list
    would treat a superseded failure as still-current, or a stale completed
    entry as more current than an in-flight rerun — either way blocking (or
    wrongly clearing) the merge. See :func:`_rollup_recency` for the ordering.
    """
    latest: dict[str, dict] = {}
    order: list[str] = []
    for item in rollup:
        if not isinstance(item, dict):
            continue
        key = item.get("context") or item.get("name") or ""
        if key not in latest:
            order.append(key)
            latest[key] = item
        elif _rollup_recency(item) >= _rollup_recency(latest[key]):
            latest[key] = item
    return [latest[key] for key in order]


_CHECK_NAME_CAP = 5


def _check_names(names: object) -> tuple[int, str]:
    """``(count, "a, b, c, and N more")`` for a list of check names, capped for display."""
    listed = [str(n) for n in names] if isinstance(names, list) else []
    shown = ", ".join(listed[:_CHECK_NAME_CAP])
    extra = len(listed) - _CHECK_NAME_CAP
    return len(listed), f"{shown}, and {extra} more" if extra > 0 else shown


def _merge_state_reason(merge_state: str, ci: object, base: str, pr: object) -> tuple[str, str]:
    """``(reason_code, reason)`` for a merge state that is not mergeable.

    Pure: a function of GitHub's ``mergeStateStatus`` and the CI snapshot. The refusal is
    unchanged; only the words are. ``UNSTABLE`` and ``BLOCKED`` read the CI snapshot first,
    because a head whose checks have merely not finished reports ``UNSTABLE`` and reads as
    a failure otherwise.
    """
    ci = ci if isinstance(ci, dict) else {}
    pending_n, pending_names = _check_names(ci.get("pending_checks"))
    failing_n, failing_names = _check_names(ci.get("failing_checks"))
    ci_note = ""
    if failing_n:
        ci_note = f"{failing_n} {'check' if failing_n == 1 else 'checks'} failing: {failing_names}"
    elif pending_n:
        noun = "check" if pending_n == 1 else "checks"
        ci_note = f"{pending_n} {noun} still pending: {pending_names}"
    if merge_state == "BEHIND":
        return "behind", f"branch is behind {base}; update it: gh pr update-branch {pr}"
    if merge_state == "DIRTY":
        return "conflicts", f"PR has merge conflicts with {base}; resolve them and push"
    if merge_state == "DRAFT":
        return "draft", f"PR is a draft; mark it ready for review: gh pr ready {pr}"
    if merge_state == "UNSTABLE":
        if ci_note:
            return ("checks-failing" if failing_n else "checks-pending"), ci_note
        return "unstable", "PR merge state is UNSTABLE"
    if merge_state == "BLOCKED":
        known = f"; {ci_note}" if ci_note else ""
        return (
            "blocked",
            "merge is blocked by branch protection (required reviews, required checks "
            f"or unresolved conversations){known}",
        )
    return "merge-state", f"PR merge state is {merge_state}"


def _ci_rollup_state(rollup: list[object]) -> dict[str, object]:
    failures = {
        "ACTION_REQUIRED",
        "CANCELLED",
        "ERROR",
        "FAILURE",
        "STARTUP_FAILURE",
        "STALE",
        "TIMED_OUT",
    }
    saw_check = False
    first_failure = ""
    failing: list[str] = []
    pending_checks: list[str] = []
    completed_at: dict[str, str] = {}
    for item in _dedupe_rollup(rollup):
        saw_check = True
        conclusion, pending = _rollup_verdict(item)
        name = str(item.get("context") or item.get("name") or "(unnamed check)")
        if conclusion in failures:
            first_failure = first_failure or conclusion
            failing.append(name)
            stamp = item.get("completedAt")
            if isinstance(stamp, str) and stamp.strip():
                completed_at[name] = stamp
        elif pending:
            pending_checks.append(name)
    names: dict[str, object] = {
        "failing_checks": failing,
        "pending_checks": pending_checks,
        "check_completed_at": completed_at,
    }
    if failing:
        return {"state": "fail", "reason": first_failure, **names}
    if pending_checks:
        return {"state": "pending", "reason": "check-pending", **names}
    if saw_check:
        return {"state": "pass", "reason": "all-checks-passing", **names}
    # An empty rollup is not a pass: no check has reported for this head. Kept as its
    # own state so the merge gate can apply the documented docs-only carve-out instead
    # of treating "CI has not run" as "CI is green".
    return {"state": "no-checks", "reason": "no-checks", **names}


def _verify_merge_evidence(
    args: argparse.Namespace,
    config: cfg.ProjectConfig,
    *,
    phase: str = evidence.PHASE_ALL,
) -> dict[str, object]:
    evidence_args = argparse.Namespace(
        pr=args.pr,
        issue=args.issue,
        pr_body_file=None,
        pr_comments_json=None,
        issue_comments_json=None,
        pr_reviews_json=None,
        changed_file=(),
        head_sha=None,
        pr_label=(),
        dry_run=False,
        root=args.root,
    )
    artifacts = _load_evidence_artifacts(evidence_args, config)
    changed_files = artifacts["changed_files"]
    artifacts_patches = artifacts.get("patches")
    tier = (
        classify.tier_for_files(
            changed_files,
            tier3_globs=config.knobs.tier3_globs,
            docs_globs=config.knobs.docs_gate_paths,
            allowlist_globs=config.knobs.docs_only_allowlist,
            patches=artifacts_patches,
        )
        if changed_files
        else None
    )
    # Asked directly, not inferred from `tier == 1`: `docs_only_allowlist` can keep a
    # change at TIER-1 without making it docs-*only*, and a generated site file riding
    # along with a docs edit is exactly when a workflow should have run. An unreadable
    # or empty file list is deliberately not docs-only either — this carve-out is the
    # one place an empty CI check set is tolerated, so it must fail closed.
    docs_only = classify.is_docs_only(changed_files, config.knobs.docs_gate_paths)
    ledger_record = _merge_ledger_record(args, config)
    review_contract = ship.resolve_review_contract(
        tier=tier,
        reviewer_override=args.reviewers,
        review_comments=args.review_comments,
        gates=config.gates,
        policy_pack=config.policy_pack,
        jury=args.jury,
        no_jury=args.no_jury,
        jury_advisory=args.jury_advisory,
        require_distinct_vendors=config.knobs.evidence_require_distinct_vendors,
        # `keel merge` verifies the same evidence contract ship produced, so it resolves
        # the same team — and, for the same reason, under the same panel decision that ship
        # measured rather than one taken again here (#1066). A merge gate that disagreed
        # with the ship contract about the reviewer bench, or about whether a panel sat,
        # would refuse a PR that satisfied every requirement it was given.
        assignment=_review_assignment(
            config,
            args,
            tier=tier,
            pinned=_shipped_jury_availability(artifacts, ledger_record),
        ),
        # …and reads the panel size off the same posted jury verdict `evidence-verify`
        # reads, so a jury-panel tier is held to the panel that actually ran (#1015).
        jury_panel_size=evidence.jury_panel_size(
            artifacts["pr_comments"],
            artifacts["pr_reviews"],
            head_sha=artifacts["head_sha"],
            covered_heads=artifacts.get("covered_heads", ()),
        ),
    )
    gate_label = args.gate_label or config.knobs.evidence_gate_label
    waiver_label = getattr(args, "waiver_label", None) or evidence.DEFAULT_WAIVER_LABEL
    gate = evidence.gate_decision(
        artifacts["pr_labels"],
        gate_label,
        waiver_label=waiver_label,
        head_ref=artifacts.get("head_ref"),
        pr_comments=artifacts["pr_comments"],
        pr_reviews=artifacts["pr_reviews"],
        # The same signal `evidence-verify` reads: the merge gate must not arm on less.
        ledger_records=_ship_run_records(ledger_record),
    )
    enforced = gate["enforced"]
    report = evidence.verify(
        review_contract,
        pr_comments=artifacts["pr_comments"],
        issue_comments=artifacts["issue_comments"],
        pr_reviews=artifacts["pr_reviews"],
        pr_body=artifacts["pr_body"],
        pr_title=artifacts.get("pr_title", ""),
        pr_labels=artifacts["pr_labels"],
        head_sha=artifacts["head_sha"],
        covered_heads=artifacts.get("covered_heads", ()),
        enforced=enforced,
        phase=phase,
    )
    return {
        "gate_label": gate_label,
        "waiver_label": waiver_label,
        "gate": gate,
        "enforced": enforced,
        "verification": report,
        "head_sha": artifacts["head_sha"],
        "covered_heads": list(artifacts.get("covered_heads", ())),
        "head_ref": artifacts.get("head_ref"),
        "changed_files": changed_files,
        "docs_only": docs_only,
    }


def _validated_worktree_path(root: str | Path, worktree: str) -> Path:
    root_path = Path(root).resolve()
    raw = Path(worktree)
    candidate = (root_path / raw if not raw.is_absolute() else raw).resolve()
    if candidate == root_path or root_path not in candidate.parents:
        raise ValueError("worktree path must be nested under the repository root")
    listed = git.worktree_list(cwd=str(root_path))
    if not listed.ok:
        raise ValueError(f"unable to list registered worktrees: {listed.output.strip()}")
    registered = {
        Path(line.split(" ", 1)[1]).resolve()
        for line in listed.stdout.splitlines()
        if line.startswith("worktree ")
    }
    if candidate not in registered:
        raise ValueError("worktree path is not a registered git worktree")
    return candidate


def _issue_context_provided(args: argparse.Namespace) -> bool:
    return bool(
        (getattr(args, "issue_title", None) or "").strip()
        or (getattr(args, "issue_body", None) or "").strip()
        or _issue_labels(args)
    )


#: How many capture commits the head-pin walk will step back through before it stops.
#: A ship adds one; a resumed or re-captured one might add a second. Past this bound the
#: walk stops and covers what it has proven so far, rather than reading a long history.
_COVERED_HEADS_LIMIT = 10


def _commit_facts(owner_repo: str, sha: str, *, cwd: str) -> dict[str, object] | None:
    """``{sha, parents, message, files}`` for one commit, or ``None`` when unreadable.

    Read from the API rather than the checkout, so it answers the same on a CI runner
    as in a worktree. A commit it cannot read is not a capture commit: the walk that
    consumes this removes a requirement, so an unreadable step stops it.
    """
    try:
        payload = _gh_json(["repos", owner_repo, "commits", sha], cwd=cwd)
    except ValueError:
        return None
    commit = payload.get("commit")
    parents = payload.get("parents")
    files = payload.get("files")
    entries = [f for f in files if isinstance(f, dict)] if isinstance(files, list) else None
    return {
        "sha": payload.get("sha"),
        "parents": [
            p.get("sha") for p in parents if isinstance(p, dict) and isinstance(p.get("sha"), str)
        ]
        if isinstance(parents, list)
        else None,
        "message": commit.get("message") if isinstance(commit, dict) else None,
        # **Every path the commit touches, not only where each file ended up.** The API
        # reports a rename as *one* entry — `status: renamed`, `filename` the new path,
        # `previous_filename` the old — so a commit carrying the landing marker that
        # renamed `src/keel/cli.py` into the sink read as exactly one path inside it,
        # passed the exemption, and kept the review pins over a tree that had just lost a
        # reviewed file. Counting the old path too makes that two paths, which it is.
        "files": [
            path
            for entry in entries
            for path in (entry.get("previous_filename"), entry.get("filename"))
            if isinstance(path, str)
        ]
        if entries is not None
        else None,
        "statuses": [entry.get("status") for entry in entries] if entries is not None else None,
    }


def _covered_heads(
    config: cfg.ProjectConfig,
    owner_repo: str,
    pr_number: int | None,
    head_sha: str | None,
    *,
    cwd: str,
    head_repo: str | None,
) -> tuple[str, ...]:
    """Heads that ``head_sha`` answers for because only capture commits separate them.

    Walks back from the current head: while the tip is a capture commit on top of its one
    parent — `capture.capture_only_descent` says so, the same predicate the gates read —
    the parent is covered and the walk steps to it. The first commit that is anything
    else ends it. A ship adds one capture commit, so this is ordinarily two reads.

    Walking back rather than testing each head a verdict was pinned to is what keeps it
    cheap: a pull request that went through eight review rounds has eight such heads,
    most of them ancestors by *code* commits, and each would cost a compare and a read
    per commit only to be refused.

    Empty unless this project lands learnings into the repository at all. The exemption
    exists for that mechanism; a project with no in-repo sink has no capture commits to
    exempt, and granting it anyway would turn a marker and a path into a way past a pin.

    Empty, too, unless the head lives in the base repository (``head_repo == owner_repo``).
    The exemption is for keel's own in-repo capture-land, and that only pushes the capture
    commit onto a branch in the base repo (`_land_learning_attempt` pushes to the configured
    remote). A pull request opened from a fork owns its head branch, so its author could push
    ``H = <reviewed P> + a commit carrying the capture marker over a sink-path file`` and ride
    P's verdicts onto a head no reviewer saw. Confining the walk to the base repo means only a
    pusher already trusted to merge could have added the covering commit (#1247).
    """
    if head_repo != owner_repo:
        return ()
    if not head_sha or not capture.learning_sink_in_worktree(config):
        return ()
    sink = capture.land_sink_root(config, pr_number=pr_number, base_branch=config.base_branch or "")
    covered: list[str] = []
    current = head_sha
    for _ in range(_COVERED_HEADS_LIMIT):
        facts = _commit_facts(owner_repo, current, cwd=cwd)
        parents = facts.get("parents") if facts else None
        if not isinstance(parents, list) or len(parents) != 1:
            break
        parent = parents[0]
        if not capture.capture_only_descent(parent, current, [facts], sink=sink):
            break
        covered.append(parent)
        current = parent
    return tuple(covered)


def _load_evidence_artifacts(
    args: argparse.Namespace,
    config: cfg.ProjectConfig,
) -> dict[str, object]:
    pr_body = _read_optional_text(args.pr_body_file)
    pr_title = ""
    pr_comments = _read_optional_json_list(args.pr_comments_json)
    issue_comments = _read_optional_json_list(args.issue_comments_json)
    pr_reviews = _read_optional_json_list(args.pr_reviews_json)
    changed_files = list(getattr(args, "changed_file", ()) or ())
    # No diffs from fixtures or --changed-file: the classifier then falls back to
    # the path, which is the behaviour that existed before #794.
    patches: dict[str, str] = {}
    head_sha = args.head_sha
    covered_heads: tuple[str, ...] = ()
    head_ref = getattr(args, "head_ref", None)
    issue_number = args.issue
    injected_labels = list(args.pr_label or ())
    pr_labels: list[str] = []
    using_fixtures = any(
        path is not None
        for path in (
            args.pr_body_file,
            args.pr_comments_json,
            args.issue_comments_json,
            args.pr_reviews_json,
        )
    )
    if args.dry_run:
        return {
            "pr_body": pr_body,
            "pr_title": pr_title,
            "pr_comments": [],
            "issue_comments": [],
            "pr_reviews": [],
            "issue": issue_number,
            "head_sha": head_sha,
            "covered_heads": (),
            "head_ref": head_ref,
            "changed_files": changed_files,
            "patches": {},
            "pr_labels": _dedupe_preserve(injected_labels),
        }
    if not using_fixtures:
        owner_repo = _owner_repo(config)
        pr = _gh_json(["repos", owner_repo, "pulls", str(args.pr)], cwd=args.root)
        pr_body = pr.get("body") if isinstance(pr.get("body"), str) else ""
        # Free: the same object. Used only by the verdict-substance check, which
        # compares a verdict's prose against the title it might be restating (#926).
        pr_title = pr.get("title") if isinstance(pr.get("title"), str) else ""
        head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
        head_sha = head.get("sha") if isinstance(head.get("sha"), str) else None
        head_ref = head.get("ref") if isinstance(head.get("ref"), str) else None
        # The repository the head branch lives in ("owner/repo"), null for a deleted fork.
        # A fork's differs from the base, which bars it from the capture-commit exemption.
        head_repo_obj = head.get("repo") if isinstance(head.get("repo"), dict) else {}
        head_repo = (
            head_repo_obj.get("full_name")
            if isinstance(head_repo_obj.get("full_name"), str)
            else None
        )
        pr_labels = _label_names(pr.get("labels"))
        changed_files = _pr_changed_files(owner_repo, args.pr, cwd=args.root)
        patches = _pr_patches(owner_repo, args.pr, cwd=args.root)
        pr_comments = _gh_json_list(
            ["repos", owner_repo, "issues", str(args.pr), "comments"], cwd=args.root
        )
        pr_reviews = _gh_json_list(
            ["repos", owner_repo, "pulls", str(args.pr), "reviews"], cwd=args.root
        )
        if issue_number is None:
            issue_number = _linked_issue_from_body(pr_body)
        if issue_number is not None:
            issue_comments = _gh_json_list(
                ["repos", owner_repo, "issues", str(issue_number), "comments"], cwd=args.root
            )
        covered_heads = _covered_heads(
            config, owner_repo, args.pr, head_sha, cwd=args.root, head_repo=head_repo
        )
    elif issue_number is None:
        issue_number = _linked_issue_from_body(pr_body)
    return {
        "pr_body": pr_body,
        "pr_title": pr_title,
        "pr_comments": pr_comments,
        "issue_comments": issue_comments,
        "pr_reviews": pr_reviews,
        "issue": issue_number,
        "head_sha": head_sha,
        # Offline fixtures never walk: a supplied `--head-sha` and supplied comments are a
        # closed world, and reaching out to GitHub from one would make the result depend
        # on a network the caller chose not to use.
        "covered_heads": covered_heads,
        "head_ref": head_ref,
        "changed_files": changed_files,
        "patches": patches,
        "pr_labels": _dedupe_preserve([*pr_labels, *injected_labels]),
    }


def _evidence_ledger_record(
    args: argparse.Namespace,
    config: cfg.ProjectConfig,
) -> dict[str, object] | None:
    """Load the ship_run ledger record for the PR under verification.

    Reads the run ledger (offline fixture via ``--ledger-jsonl`` or the configured
    path under ``--root``) and returns the latest matching ship_run record, or
    ``None`` when no record matches — preserving marker-only closure behavior.
    """
    fixture = getattr(args, "ledger_jsonl", None)
    if fixture is not None:
        records = ledger.parse_records(
            Path(fixture).read_text(encoding="utf-8"), warn=_ledger_warning
        )
    else:
        records = ledger.read_records(ledger.resolve_path(args.root, config), warn=_ledger_warning)
    return ledger.latest_ship_run_for_pr(records, args.pr)


def _ship_run_records(record: dict[str, object] | None) -> list[dict[str, object]]:
    """The ``ledger_records`` arming signal for :func:`keel.evidence.gate_decision`.

    Only the ship_run record matched to *this* pull request — the one both gates already
    load — so another PR's run in the same ledger can never arm this one.
    """
    return [record] if record is not None else []


def _merge_ledger_record(
    args: argparse.Namespace,
    config: cfg.ProjectConfig,
) -> dict[str, object] | None:
    """The same ship_run record, for the merge gate, and never fatal there (#1066).

    ``keel merge`` reads the ledger only to learn which panel decision this pull request was
    shipped under. That sharpens the contract when the record is readable and is nothing at
    all when it is not — an unreadable or malformed ledger must not turn the merge gate into
    a refusal, where ``evidence-verify`` (which reads the record as *evidence*) rightly
    still fails on one.
    """
    try:
        return _evidence_ledger_record(args, config)
    except ledger.LedgerError:
        return None


def _label_names(labels: object) -> list[str]:
    if not isinstance(labels, list):
        return []
    return [
        label["name"]
        for label in labels
        if isinstance(label, dict) and isinstance(label.get("name"), str)
    ]


def _dedupe_preserve(values: list[str]) -> list[str]:
    return list(dict.fromkeys(values))


def _owner_repo(config: cfg.ProjectConfig) -> str:
    if not config.owner or not config.repo:
        raise ValueError("project config must define owner and repo for live evidence fetch")
    return f"{config.owner}/{config.repo}"


def _run_context_warnings(args: argparse.Namespace) -> list[str]:
    if not getattr(args, "live", False) or not getattr(args, "append_ledger", False):
        return []
    warnings = []
    if not _nonblank(getattr(args, "host_agent", None)):
        warnings.append("missing host_agent in live run context")
    return warnings


def _implementer_vocabulary_warnings(
    args: argparse.Namespace,
    config: cfg.ProjectConfig,
) -> list[str]:
    """Warn when ``actors.implementer`` names a vendor keel does not know (#1013).

    A warning, deliberately, not a refusal: the live ledger already carries records
    written before this check existed (``gemini:``), and hard-failing the append would
    make the ledger *less* complete than the wrong value it is meant to flag. It is
    also kept out of :func:`_run_context_warnings` so ``--strict-run-context`` does not
    quietly promote it to a hard failure. ``evidence-verify``'s
    ``attribution-vocabulary`` finding is the blocking half of this pair.
    """
    if not getattr(args, "live", False) or not getattr(args, "append_ledger", False):
        return []
    implementer = getattr(args, "implementer", None)
    if not _nonblank(implementer):
        return []
    vendor, _ = agents.split_delegate(implementer.strip())
    vendor = vendor.strip().lower()
    known = agents.known_vendors(config)
    if vendor in known:
        return []
    return [
        (
            f"implementer vendor {vendor!r} is not one of keel's delegate vendors "
            f"({', '.join(sorted(known))}); the PR's agent:/model: labels will not match "
            "what `keel attribution` produces"
        )
    ]


def _nonblank(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _comment_artifact_marker(artifact: str) -> str:
    markers = {
        "closure-comment": closure.COMMENT_MARKER,
        "issue-update": artifacts.ISSUE_UPDATE_MARKER,
        "review-verdict": evidence.REVIEW_VERDICT_MARKER,
        "jury-verdict": evidence.JURY_VERDICT_MARKER,
        "review-cycle-summary": artifacts.REVIEW_CYCLE_SUMMARY_MARKER,
        "extension-result": artifacts.EXTENSION_RESULT_MARKER,
        "step-handoff": artifacts.STEP_HANDOFF_MARKER,
        "run-control-halt": artifacts.RUN_CONTROL_HALT_MARKER,
        "ship-provenance": evidence.SHIP_PROVENANCE_MARKER,
    }
    return markers[artifact]


def _parse_comment_target(raw: str) -> tuple[str, int]:
    match = re.fullmatch(r"(?P<kind>issue|pr):(?P<number>[1-9]\d*)", raw.strip())
    if not match:
        raise ValueError("--target must use issue:<number> or pr:<number>")
    return match.group("kind"), int(match.group("number"))


def _looks_like_body_file_literal(body: str) -> bool:
    stripped = body.strip()
    return bool(re.fullmatch(r"@(?:/|~|\.\.?/).+", stripped))


def _find_comment_match(
    comments: list[dict[str, object]],
    *,
    marker: str,
    run_id: str | None,
) -> dict[str, object] | None:
    if run_id is None:
        return None
    matches: list[dict[str, object]] = []
    for comment in comments:
        body = comment.get("body")
        if not isinstance(body, str) or marker not in body:
            continue
        if not _comment_has_run_id(body, run_id):
            continue
        matches.append(comment)
    return matches[-1] if matches else None


def _with_run_id_marker(body: str, run_id: str | None) -> str:
    """Append the ``keel.run-id`` marker so a re-post can find and edit *this* comment.

    Idempotency is matched on marker **and** run-id (:func:`_find_comment_match`), but
    no ship renderer emitted a run-id in a form :func:`_comment_has_run_id` recognises —
    the closure comment writes ``- **Run id:** <id>``, and the review/jury verdicts write
    none at all — so every resume re-posted instead of editing. Stamping it here rather
    than in the renderers keeps it out of the *content*: closure fidelity compares the
    posted body against the canonical render, and `evidence` strips this line before
    comparing, so a body can be both idempotent and verbatim.
    """
    if not run_id or _comment_has_run_id(body, run_id):
        return body
    return f"{body.rstrip()}\n\n<!-- keel.run-id: {run_id} -->\n"


def _comment_has_run_id(body: str, run_id: str) -> bool:
    run_id_escaped = re.escape(run_id)
    combined_pattern = (
        rf"^\s*(?:run[-_ ]?id)\s*:\s*{run_id_escaped}\s*$|"
        rf"<!--\s*keel\.run-id:\s*{run_id_escaped}\s*-->"
    )
    return bool(re.search(combined_pattern, body, re.IGNORECASE | re.MULTILINE))


def _finish_post_comment(args: argparse.Namespace, payload: dict[str, object], *, code: int) -> int:
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        target = payload["target"]
        if isinstance(target, dict):
            rendered_target = f"{target.get('kind')}:{target.get('number')}"
        else:
            rendered_target = str(target)
        print(f"keel post-comment — {payload.get('action')}  {rendered_target}")
        print(f"  artifact      : {payload.get('artifact')}")
        print(f"  transport     : {payload.get('transport')}")
        if payload.get("comment_id") is not None:
            print(f"  comment       : {payload.get('comment_id')}")
    return code


def _read_optional_text(path: str | None) -> str:
    return Path(path).read_text(encoding="utf-8") if path else ""


def _read_json_object(path: str) -> dict[str, object]:
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return value


def _dedupe_ints(values: list[int]) -> list[int]:
    """Return a new list with duplicates removed, preserving order."""
    return list(dict.fromkeys(values))


def _read_json_list(path: str, *, missing_ok: bool = False) -> list[dict[str, object]]:
    p = Path(path)
    if missing_ok and not p.exists():
        return []
    value = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ValueError(f"{path} must contain a JSON array of objects")
    return value


def _write_json_list(path: str, value: list[dict[str, object]]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _read_optional_json_list(path: str | None) -> list[dict[str, object]]:
    if path is None:
        return []
    return _read_json_list(path)


def _event_from_args(args: argparse.Namespace) -> dict[str, object] | None:
    if args.event_json:
        event = _read_json_object(args.event_json)
    else:
        fields = {
            "step_id": args.step,
            "slot": args.slot,
            "action": args.action,
            "output_fingerprint": args.output_fingerprint,
            "diff_fingerprint": args.diff_fingerprint,
            "work_units": args.work_units,
            # Who ran the round, so `keel runcontrols` can answer "fixed by whom" (#1016).
            "provider": args.provider,
            "attribution": args.attribution,
            "stage": args.stage,
            "round": args.round,
        }
        event = {key: value for key, value in fields.items() if value not in (None, "")}
        if args.soft_failure:
            event["soft_failure"] = True
    return event or None


def _step_caps_from_args(values: list[str]) -> dict[str, int]:
    caps: dict[str, int] = {}
    for raw in values:
        if "=" not in raw:
            raise ValueError("--step-cap must use SLOT=N")
        slot, value = raw.split("=", 1)
        slot = slot.strip()
        try:
            parsed = int(value)
        except ValueError as exc:
            raise ValueError("--step-cap value must be a positive integer") from exc
        if not slot or parsed <= 0:
            raise ValueError("--step-cap must use SLOT=N with N > 0")
        caps[slot] = parsed
    return caps


def _verdict_count_arg(value: str) -> tuple[int, int]:
    if "=" not in value:
        raise argparse.ArgumentTypeError("--verdict-count must use PR=N")
    pr_raw, count_raw = value.split("=", 1)
    try:
        pr = int(pr_raw)
        count = int(count_raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("--verdict-count must use PR=N with integers") from exc
    if pr <= 0 or count < 0:
        raise argparse.ArgumentTypeError("--verdict-count requires PR>0 and N>=0")
    return pr, count


GATE_RESULTS = ("pass", "fail")


def _gate_result_arg(value: str) -> tuple[str, str]:
    """Parse ``--gate-result ID=pass|fail``."""
    if "=" not in value:
        raise argparse.ArgumentTypeError("--gate-result must use ID=pass|fail")
    gate_id, _, verdict = value.partition("=")
    gate_id, verdict = gate_id.strip(), verdict.strip().lower()
    if not gate_id:
        raise argparse.ArgumentTypeError("--gate-result requires a gate id")
    if verdict not in GATE_RESULTS:
        raise argparse.ArgumentTypeError(
            f"--gate-result verdict must be one of {', '.join(GATE_RESULTS)}"
        )
    return gate_id, verdict


def _phase_implementer_arg(value: str) -> tuple[str, str]:
    """Parse ``--phase-implementer PHASE=LABEL`` (PHASE one of the two s4 phases)."""
    if "=" not in value:
        raise argparse.ArgumentTypeError("--phase-implementer must use PHASE=LABEL")
    phase, _, label = value.partition("=")
    phase, label = phase.strip().lower(), label.strip()
    if phase not in tdd.PHASES:
        raise argparse.ArgumentTypeError(
            f"--phase-implementer phase must be one of {', '.join(tdd.PHASES)}"
        )
    if not label:
        raise argparse.ArgumentTypeError("--phase-implementer requires an implementer label")
    return phase, label


def _loop_iteration_arg(value: str) -> tuple[int, str, bool]:
    """Parse ``--loop-iteration K=SHA:pass|fail`` (#1165)."""
    if "=" not in value:
        raise argparse.ArgumentTypeError("--loop-iteration must use K=SHA:pass|fail")
    number, _, rest = value.partition("=")
    sha, _, verdict = rest.partition(":")
    try:
        iteration = int(number.strip())
    except ValueError:
        raise argparse.ArgumentTypeError("--loop-iteration K must be an integer") from None
    if iteration < 1:
        raise argparse.ArgumentTypeError("--loop-iteration K is 1-based")
    if not re.fullmatch(r"[0-9a-fA-F]{7,40}", sha.strip()):
        raise argparse.ArgumentTypeError(
            "--loop-iteration requires the iteration's commit SHA (7-40 hex characters)"
        )
    if verdict.strip().lower() not in ("pass", "fail"):
        raise argparse.ArgumentTypeError("--loop-iteration verdict must be pass or fail")
    # Git spells a SHA in lowercase; the ledger and the closure record it as git would.
    return iteration, sha.strip().lower(), verdict.strip().lower() == "pass"


def _gh_json(args: list[str], *, cwd: str) -> dict[str, object]:
    endpoint = "/".join(args)
    result = run_argv(["gh", "api", endpoint], cwd=cwd)
    if not result.ok:
        raise ValueError(f"gh api {endpoint} failed: {result.output.strip()}")
    value = json.loads(result.stdout or "{}")
    if not isinstance(value, dict):
        raise ValueError(f"gh api {endpoint} did not return a JSON object")
    return value


def _gh_json_list(args: list[str], *, cwd: str) -> list[dict[str, object]]:
    endpoint = "/".join(args)
    result = run_argv(["gh", "api", "--paginate", "--slurp", endpoint], cwd=cwd)
    if not result.ok:
        raise ValueError(f"gh api {endpoint} failed: {result.output.strip()}")
    value = json.loads(result.stdout or "[]")
    if value and all(isinstance(item, list) for item in value):
        value = [entry for page in value for entry in page]
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ValueError(f"gh api {endpoint} did not return a JSON array")
    return value


def _pr_changed_files(owner_repo: str, pr: int, *, cwd: str) -> list[str]:
    files = _gh_json_list(["repos", owner_repo, "pulls", str(pr), "files"], cwd=cwd)
    return [item["filename"] for item in files if isinstance(item.get("filename"), str)]


def _pr_patches(owner_repo: str, pr: int, *, cwd: str) -> dict[str, str]:
    """Per-file diff hunks, keyed by path — the evidence :mod:`keel.classify` needs
    to tell "added a CI job" from "changed what the workflow can reach" (#794).

    Read from the response ``_pr_changed_files`` already fetches: ``pulls/{n}/files``
    carries ``patch`` alongside ``filename``, so this costs no extra API call.

    A file GitHub omits a patch for — binaries, anything past its per-file size cap
    — is simply absent, which lands it in the classifier's no-evidence case and
    leaves the path deciding its tier, exactly as before this existed.
    """
    files = _gh_json_list(["repos", owner_repo, "pulls", str(pr), "files"], cwd=cwd)
    return {
        item["filename"]: item["patch"]
        for item in files
        if isinstance(item.get("filename"), str) and isinstance(item.get("patch"), str)
    }


def _linked_issue_from_body(body: str) -> int | None:
    match = re.search(
        r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#(?P<n>[1-9]\d*)", body, re.IGNORECASE
    )
    return int(match.group("n")) if match else None


def _approved_consent(
    args: argparse.Namespace,
    config: cfg.ProjectConfig,
    has_standing_scope: bool,
) -> tuple[tuple[str, ...], str, str | None, str]:
    mode = _consent_mode(args, config)
    return consent.resolve_approved_consent(
        mode=mode,
        explicit_scopes=tuple(getattr(args, "approve_scope", ()) or ()),
        operator=getattr(args, "operator", None),
        is_live=getattr(args, "live", False),
        has_standing_scope=has_standing_scope,
        env_scopes=os.environ.get("KEEL_APPROVE_SCOPE"),
        env_operator=os.environ.get("KEEL_OPERATOR"),
        config_approved_scopes=config.automation.approved_scopes,
        config_operator=config.automation.operator,
    )


def _consent_mode(args: argparse.Namespace, config: cfg.ProjectConfig) -> str:
    return consent.resolve_consent_mode(
        getattr(args, "consent_mode", None),
        config.consent_mode,
        env_mode=os.environ.get("KEEL_CONSENT_MODE"),
    )


def _has_live_consent_scope(
    args: argparse.Namespace,
    command: str,
    config: cfg.ProjectConfig,
    requirement: runtime.CapabilityRequirement,
    loaded: dict,
) -> bool:
    return standalone._has_live_consent_scope(args, command, config, requirement, loaded)


def _cmd_capabilities(args: argparse.Namespace) -> int:
    report = runtime.detect(args.root)
    transport = github_transport.resolve(report)
    requirement = runtime.CapabilityRequirement()
    problems: list[str] = []
    if args.path:
        try:
            config = cfg.load_config(args.path)
        except FileNotFoundError:
            print(f"no such config: {args.path}", file=sys.stderr)
            return 1
        except cfg.ConfigError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        loaded, problems = load_extensions(config, args.root, strict=False)
        requirement = _capability_requirement(args.for_command, config, loaded, pr=args.pr)
    evaluation = runtime.evaluate(requirement, report)
    if args.json:
        print(
            json.dumps(
                {
                    "report": report.as_dict(),
                    "github_transport": transport.as_dict(),
                    "evaluation": evaluation.as_dict(),
                    "extension_problems": problems,
                },
                indent=2,
                sort_keys=True,
            )
        )
    else:
        print(report.render())
        print(transport.render())
        if args.path:
            print(evaluation.render())
        for prob in problems:
            print(f"  ! extension not loaded: {prob}", file=sys.stderr)
    return 0 if evaluation.ok else 1


def _cmd_project_commands(args: argparse.Namespace) -> int:
    try:
        config = cfg.load_config(args.path)
    except FileNotFoundError:
        print(f"no such config: {args.path}", file=sys.stderr)
        return 1
    except cfg.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    commands = project_commands.list_project_commands(config)
    if args.json:
        print(
            json.dumps(
                {"project_commands": [command.as_dict() for command in commands]},
                indent=2,
                sort_keys=True,
            )
        )
    else:
        if not commands:
            print("project commands: none")
            return 0
        print("project commands:")
        for command in commands:
            caps = []
            if command.required_capabilities:
                caps.append("required=" + ",".join(command.required_capabilities))
            if command.optional_capabilities:
                caps.append("optional=" + ",".join(command.optional_capabilities))
            cap_text = f" ({'; '.join(caps)})" if caps else ""
            runner = f" -> {command.command}" if command.command else ""
            print(f"  {command.name}{runner}{cap_text}")
    return 0


def _ask(prompt: str, default: str) -> str:
    try:
        raw = input(f"{prompt} [{default}]: " if default else f"{prompt}: ").strip()
    except EOFError:
        # No interactive input (stdin closed/piped, or a CI runner): take the default, exactly
        # as an empty answer would. A `--wizard` run with no TTY then produces the all-defaults
        # config instead of crashing with an unhandled EOFError (#1247).
        return default
    return raw or default


def _warn(message: str) -> None:
    print(message, file=sys.stderr)


def _ledger_warning(message: str) -> None:
    """A run-ledger record kind this keel skipped, reported as every CLI warning is."""
    print(f"warning: {message}", file=sys.stderr)


def _wizard_catalog(_probe=None) -> wizard.Catalog:
    """Probe this machine so the init wizard's team step offers only usable providers.

    ``keel init`` runs before a config exists, so the probe sees the built-in vendors
    and the machine-level registry — which is exactly the set an operator scaffolding a
    new repository can actually staff a team from.
    """
    probe = _probe if _probe is not None else providerprobe.collect
    return wizard.Catalog.from_report(probe(None))


def _cmd_init(args: argparse.Namespace) -> int:
    root = Path(args.root)
    target = root / ".keel" / "project.yaml"
    if target.exists() and not args.force:
        print(
            f"{target} already exists; refusing to overwrite project config "
            "(use --force only if you intentionally want to replace it). "
            "Project extensions are not touched.",
            file=sys.stderr,
        )
        return 1
    owner, repo = _derive_owner_repo(root)
    try:
        if getattr(args, "auto", False):
            text, meta = scaffold.auto_detect_config(root, repo=repo, owner=owner)
            stack = meta["stack"]
            print("keel init --auto")
            print(f"  stack        : {meta['stack']} ({meta['platform']})")
            print(f"  owner/repo   : {(owner + '/' if owner else '') + repo}")
            print(f"  base branch  : {meta['base_branch']}")
            print(f"  build gate   : {meta['build_cmd'] or _UNSET_BUILD_NOTE}")
            if meta.get("lint_cmd"):
                print(f"  lint gate    : {meta['lint_cmd']}")
        elif args.wizard:
            stack = scaffold.detect_stack(root)
            print(f"keel init wizard — detected stack: {stack} (Enter accepts each default)")
            text = scaffold.wizard(
                stack,
                _ask,
                repo=repo,
                owner=owner,
                base_default=scaffold.detect_base_branch(root),
                catalog=_wizard_catalog(),
                notify=_warn,
                root=root,
            )
        else:
            stack = scaffold.detect_stack(root)
            text = scaffold.default_config(
                stack,
                repo=repo,
                owner=owner,
                base_branch=scaffold.detect_base_branch(root),
                root=root,
            )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    workspace.ensure_runtime_gitignore(target.parent)
    if args.force:
        print(
            "warning: --force replaced .keel/project.yaml; .keel/extensions/ was not touched",
            file=sys.stderr,
        )
    print(f"wrote {target}  (detected stack: {stack})")
    if not getattr(args, "auto", False) and scaffold.missing_build_gate(text):
        print(f"  build gate   : {_UNSET_BUILD_NOTE}")
    return 0


#: What ``init`` / ``setup`` print for a project scaffolded without a build command (#1328),
#: so the first blocked run holds no surprise.
_UNSET_BUILD_NOTE = (
    "not configured — set knobs.build_gate_cmd in .keel/project.yaml to the command that "
    "runs your tests; until then the build gate blocks every run"
)


def _derive_owner_repo(root: Path) -> tuple[str | None, str]:
    """``(owner, repo)`` for a scaffolded config, from origin's URL when it names a pair.

    A fresh scaffold that set ``repo`` to the directory name and no ``owner`` produced a config
    whose live evidence and merge runs exit 1 (`_owner_repo` needs both). Reading them from the
    ``origin`` remote fills both for the common case (a clone). With no remote, or a URL that
    names no pair, it falls back to ``(None, <directory name>)`` — the old behaviour, and one
    ``keel validate`` still accepts — so the operator sets ``owner`` by hand (#1247).
    """
    fallback_repo = root.resolve().name
    pair = git.owner_repo_from_url(git.remote_url("origin", cwd=str(root)))
    return pair if pair is not None else (None, fallback_repo)


def _render_scaffolded_config(root: Path, *, wizard: bool) -> tuple[str, str]:
    stack = scaffold.detect_stack(root)
    owner, repo = _derive_owner_repo(root)
    base_branch = scaffold.detect_base_branch(root)
    if wizard:
        print(f"keel setup wizard — detected stack: {stack} (Enter accepts each default)")
        return (
            scaffold.wizard(
                stack,
                _ask,
                repo=repo,
                owner=owner,
                base_default=base_branch,
                catalog=_wizard_catalog(),
                notify=_warn,
                root=root,
            ),
            stack,
        )
    return (
        scaffold.default_config(stack, repo=repo, owner=owner, base_branch=base_branch, root=root),
        stack,
    )


def _report_install(surface: str, installed: list[str], skipped: list[str]) -> None:
    for name in installed:
        print(f"  installed  [{surface}] {name}")
    for name in skipped:
        print(f"  skipped    [{surface}] {name}  (exists; --force to overwrite)")


def _report_adapter_rows(rows: dict[str, list[install.AdapterFileStatus]]) -> None:
    for surface, statuses in rows.items():
        for row in statuses:
            detail = f" — {row.detail}" if row.detail else ""
            print(f"  {row.status:<16} [{surface}] {row.name}  {row.path}{detail}")


def _project_only_commands(root: str | Path) -> set[str]:
    """Command names the project declares as project-only (never flagged as orphan).

    Reads ``.keel/project.yaml`` from ``root`` if present; absent or invalid config yields an
    empty set so the scan stays fail-soft and consumer-neutral.
    """
    path = Path(root) / ".keel" / "project.yaml"
    if not path.exists():
        return set()
    try:
        config = cfg.load_config(path)
    except cfg.ConfigError:
        return set()
    return {cmd.name for cmd in project_commands.list_project_commands(config)}


def _scan_orphans(root: str | Path, *, include_unmanaged: bool) -> list[install.OrphanFileStatus]:
    """Run the pure orphan/unmanaged scan with the default known-command set."""
    return install.scan_surface_orphans(
        root,
        known_commands=install.default_known_commands(),
        project_only=_project_only_commands(root),
        include_unmanaged=include_unmanaged,
    )


def _report_orphan_rows(orphans: list[install.OrphanFileStatus]) -> None:
    for row in orphans:
        print(f"  {row.category:<16} [{row.surface}] {row.name}  {row.path} — {row.reason}")


#: PyPI JSON metadata endpoint for the published distribution.
_PYPI_LATEST_URL = "https://pypi.org/pypi/keel-workflow/json"


def _fetch_latest_pypi_version(
    *, url: str = _PYPI_LATEST_URL, timeout: float = 3.0, _opener=None
) -> str | None:
    """Fetch the latest ``keel-workflow`` version from PyPI. Thin, fail-soft I/O.

    Returns the version string, or ``None`` on any failure (offline, timeout,
    HTTP error, malformed JSON) so ``keel doctor`` degrades to ``latest: unknown``
    rather than crashing or blocking.

    The seam is the **opener**, not an open callable, so the default path
    constructs :func:`keel.api_delegate.build_http_only_opener` inside code a test
    can reach. #811 replaced plain ``urlopen`` with a non-redirecting opener and
    shipped no test; #810 squashed a stale base over it and restored ``urlopen``
    for six days with CI green throughout (#934). The construction sat behind
    ``pragma: no cover`` as a live-network boundary, so no test could have noticed
    — moving it out of that block is the part that makes the next revert fail CI.
    """
    from urllib.parse import urlparse

    if urlparse(url).scheme.lower() not in ("http", "https"):
        return None  # restrict to http(s): no file://, ftp://, or custom schemes

    opener = _opener if _opener is not None else api_delegate.build_http_only_opener()
    try:
        with opener.open(url, timeout=timeout) as response:
            payload = json.loads(response.read(50 * 1024 * 1024).decode("utf-8"))
        version = payload["info"]["version"]
        return version if isinstance(version, str) else None
    except Exception:
        return None


def _doctor_state_paths(root: str, config: cfg.ProjectConfig) -> list[dict[str, object]]:
    """Resolve the configured ledger + checkpoint paths and probe their existence."""
    entries: list[dict[str, object]] = []
    for label, resolver, error in (
        ("ledger", ledger.resolve_path, ledger.LedgerError),
        ("checkpoint", checkpoint.resolve_path, checkpoint.CheckpointError),
    ):
        try:
            path = resolver(root, config)
        except error as exc:
            entries.append({"label": label, "path": None, "status": "invalid", "reason": str(exc)})
            continue
        entries.append(
            {
                "label": label,
                "path": str(path),
                "status": "present" if path.exists() else "missing",
                "reason": "",
            }
        )
    return entries


def _doctor_checkout_root(root: str) -> str | None:
    """Resolve ``root`` to a keel checkout root, or ``None`` when it is not one.

    Thin I/O for the ``checkout_binding`` check: the pure classifier only compares
    paths, so deciding whether ``root`` even *is* a keel source checkout (rather
    than an arbitrary directory keel was pointed at) belongs here.
    """
    candidate = Path(root).resolve()
    marker = candidate / "src" / "keel" / "__init__.py"
    return str(candidate) if marker.is_file() else None


#: what a candidate interpreter is asked about itself — one JSON line on stdout,
#: so nothing has to be parsed out of a version banner.
_PYTHON_PROBE = (
    "import json, sys\n"
    "try:\n"
    "    import yaml  # noqa: F401\n"
    "    has_yaml = True\n"
    "except Exception:\n"
    "    has_yaml = False\n"
    'print(json.dumps({"version": ".".join(map(str, sys.version_info[:3])),'
    ' "yaml": has_yaml}))\n'
)
#: seconds for one interpreter probe / resolver run — both are local and instant.
_PYTHON_PROBE_TIMEOUT_S = 30


def _short(text: str, limit: int = 160) -> str:
    """Collapse tool output to one short line for a check's summary."""
    return " ".join(text.split())[:limit]


def _no_interpreter(source: str, reason: str) -> dict[str, object]:
    """The build gate has no interpreter to run on — facts for the pure check."""
    return {
        "interpreter": None,
        "source": source,
        "version": None,
        "yaml": False,
        "reason": reason,
    }


def _kw(_run):
    """Pass ``_run`` through only when provided (so the default subprocess is used otherwise)."""
    return {"_run": _run} if _run is not None else {}


def _probe_python(interpreter: str, source: str, *, _run=None) -> dict[str, object]:
    """Ask ``interpreter`` for its version and whether PyYAML imports there."""
    if interpreter == sys.executable:
        # No subprocess for the interpreter already running this command.
        return {
            "interpreter": interpreter,
            "source": source,
            "version": ".".join(str(part) for part in sys.version_info[:3]),
            "yaml": importlib.util.find_spec("yaml") is not None,
            "reason": "",
        }
    result = run_argv(
        [interpreter, "-c", _PYTHON_PROBE], timeout=_PYTHON_PROBE_TIMEOUT_S, **_kw(_run)
    )
    try:
        payload = json.loads(result.stdout) if result.ok else {}
        version = str(payload["version"])
        has_yaml = bool(payload["yaml"])
    except (ValueError, KeyError, TypeError):
        return {
            "interpreter": interpreter,
            "source": source,
            "version": None,
            "yaml": False,
            "reason": f"probing {interpreter} failed: {_short(result.output)}",
        }
    return {
        "interpreter": interpreter,
        "source": source,
        "version": version,
        "yaml": has_yaml,
        "reason": "",
    }


def _doctor_python_toolchain(
    root: str,
    config: cfg.ProjectConfig | None,
    *,
    _run=None,
    _which=None,
    _env=None,
) -> dict[str, object]:
    """Which interpreter will the configured build gate actually run on?

    Thin I/O for the ``python_toolchain`` check — the classifier in
    :mod:`keel.doctor` only reads the facts this gathers.

    A gate that is not ``make`` runs in this process's world, so the answer is
    ``sys.executable``. A ``make`` gate runs whatever the Makefile resolves: an
    exported ``PY`` when the operator set one, else this repository's
    ``scripts/find_python.sh``, else — a project whose Makefile has no resolver —
    plain ``python3`` off PATH, which is exactly the interpreter #1022 is about.

    Every boundary is injectable (``_run`` is the subprocess seam threaded into
    :func:`~keel.runner.run_argv`, ``_which`` the PATH lookup, ``_env`` the
    environment), so the check is unit-tested offline against stub interpreters.
    """
    which = shutil.which if _which is None else _which
    env = os.environ if _env is None else _env
    if config is not None and not config.knobs.build_gate_cmd:
        # No build gate configured (#1328): no interpreter will run it, so there is
        # nothing to probe — and naming one would claim a gate that does not exist.
        return {
            "interpreter": None,
            "source": "knobs.build_gate_cmd (unset)",
            "version": None,
            "yaml": False,
            "reason": "",
            "configured": False,
        }
    gate = (config.knobs.build_gate_cmd or "") if config is not None else ""
    if gate.split()[:1] != ["make"]:
        return _probe_python(sys.executable, "sys.executable", _run=_run)
    override = env.get("PY", "").strip()
    if override:
        return _probe_python(override, "PY (environment)", _run=_run)
    fallback = which("python3")
    resolver = Path(root) / "scripts" / "find_python.sh"
    if resolver.is_file():
        # `doctor` is read-only (docs/keel/cli.md). The make gate resolves its interpreter
        # through this script at gate time, but the script comes from the inspected checkout
        # — a clone, a fork's pull-request branch could ship a hostile one — so a diagnostic
        # must not run it (#1247). Report a PATH baseline and name where the real resolution
        # happens, rather than executing a project-supplied program for a version check.
        source = "scripts/find_python.sh (not run by doctor; PATH python3 shown)"
        if not fallback:
            return _no_interpreter(
                "scripts/find_python.sh (not run by doctor)",
                "the make gate resolves python via scripts/find_python.sh, which doctor does "
                "not execute; no python3 on PATH as a baseline",
            )
        return _probe_python(fallback, source, _run=_run)
    if not fallback:
        return _no_interpreter("python3 on PATH", "no python3 on PATH for the make build gate")
    return _probe_python(fallback, "python3 on PATH", _run=_run)


def _doctor_policy_labels(
    config: cfg.ProjectConfig | None,
    *,
    root: str = ".",
    offline: bool = False,
    _which=None,
    _run=None,
) -> dict[str, object] | None:
    """Which declared labels exist on the project's repository (#1021)?

    Thin I/O for the ``policy_labels`` check: :mod:`keel.doctor` derives the declared
    set and the difference, this reads the repository's side of it through one
    ``gh label list``. Fail-soft in every direction — no config, no ``owner``/``repo``,
    ``--offline``, no ``gh`` on PATH, an unauthenticated or unreachable GitHub — each
    returns facts carrying a ``reason`` and ``available: False``, which the pure check
    reports as ``skipped``. It never raises and never fails a run.

    ``_which`` and ``_run`` are the injectable seams, so the whole path is unit-tested
    offline against a stubbed ``gh``.
    """
    if config is None:
        return None
    declared = doctor.declared_labels(
        config.policy_pack, attribution=agents.attribution_labels(config)
    )
    repo = f"{config.owner}/{config.repo}" if config.owner and config.repo else None
    facts: dict[str, object] = {
        "repo": repo,
        "declared": list(declared),
        "existing": [],
        "missing": [],
        "commands": [],
        "available": False,
        "reason": "",
    }
    if repo is None:
        facts["reason"] = "project config names no owner/repo — labels not checked"
        return facts
    if offline:
        facts["reason"] = f"--offline: labels on {repo} not read"
        return facts
    which = shutil.which if _which is None else _which
    if not which("gh"):
        facts["reason"] = f"gh not found on PATH — labels on {repo} not read"
        return facts
    result = github.list_labels(repo=repo, cwd=root, **_kw(_run))
    if not result.ok:
        facts["reason"] = f"gh label list failed: {_short(result.output)}"
        return facts
    try:
        existing = [str(row["name"]) for row in json.loads(result.stdout)]
    except (ValueError, TypeError, KeyError, AttributeError):
        facts["reason"] = f"gh label list returned unreadable JSON: {_short(result.stdout)}"
        return facts
    missing = doctor.missing_labels(declared, existing)
    facts.update(
        {
            "available": True,
            "existing": sorted(existing),
            "missing": list(missing),
            "commands": [shlex.join(github.label_create_argv(name, repo)) for name in missing],
        }
    )
    return facts


def _doctor_github_cli(
    *, root: str = ".", offline: bool = False, _which=None, _run=None
) -> dict[str, object]:
    """Is ``gh`` on PATH, and logged in (#1334)? Thin I/O for ``github_cli``.

    One PATH lookup, then one ``gh auth status`` — skipped under ``--offline``, since
    it goes to GitHub. Fail-soft: every answer is a fact for the pure check, never an
    exception. ``_which`` and ``_run`` are the seams the offline tests use.
    """
    which = shutil.which if _which is None else _which
    gh = which("gh")
    if not gh:
        return {"gh": None, "authenticated": None, "reason": ""}
    if offline:
        return {"gh": gh, "authenticated": None, "reason": "--offline: gh auth status not run"}
    result = github.auth_status(cwd=root, **_kw(_run))
    if result.ok:
        return {"gh": gh, "authenticated": True, "reason": ""}
    if result.timed_out:
        # No answer is not a "no": the login state is unknown, so this is a check that
        # could not look, reported as such rather than as "run gh auth login".
        return {
            "gh": gh,
            "authenticated": None,
            "reason": f"gh auth status did not answer in {github.AUTH_STATUS_TIMEOUT_S}s — "
            "login state unknown (is GitHub reachable?)",
        }
    reason = _short(result.output) or f"gh auth status exited {result.code}"
    return {"gh": gh, "authenticated": False, "reason": reason}


def _doctor_agent_hosts(*, _which=None) -> dict[str, object]:
    """Which of :data:`keel.doctor.AGENT_HOSTS` are on PATH (#1334)? Lookups only."""
    which = shutil.which if _which is None else _which
    return {"hosts": [{"name": name, "path": which(name)} for name in doctor.AGENT_HOSTS]}


def _doctor_fix_labels(
    args: argparse.Namespace,
    config: cfg.ProjectConfig | None,
    facts: dict[str, object] | None,
    *,
    _run=None,
) -> int:
    """``keel doctor --fix``: create the declared labels the repository lacks.

    The one mutation ``doctor`` performs, and it is gated exactly like every other live
    keel mutation — ``consent.build_consent_contract`` over the ``labels`` side effect,
    refused unless the operator approved the ``github`` scope. Each label is created by
    the same ``gh label create`` command the warning printed; a failure is reported per
    label and makes the command exit non-zero, without stopping the rest.
    """
    stream = sys.stderr if args.json else sys.stdout
    if config is None or facts is None:
        print("--fix needs a project.yaml naming the labels to create", file=sys.stderr)
        return 1
    if not facts.get("available"):
        print(f"--fix cannot read the repository's labels: {facts.get('reason')}", file=sys.stderr)
        return 1
    missing = [str(name) for name in facts.get("missing") or ()]
    if not missing:
        print(f"nothing to fix: every declared label exists on {facts.get('repo')}", file=stream)
        return 0
    args.live = True
    try:
        approved_scopes, approval_source, approval_operator, consent_mode = _approved_consent(
            args, config, True
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    operator_consent = consent.build_consent_contract(
        command="doctor",
        side_effects=("labels",),
        dry_run=False,
        approved_scopes=approved_scopes,
        approval_source=approval_source,
        mode=consent_mode,
        operator=approval_operator,
        target=f"{facts['repo']} labels",
    )
    consent_ok, consent_message = consent.assert_operator_consent(operator_consent)
    if not consent_ok:
        print(consent_message, file=sys.stderr)
        return 1
    failed = 0
    for name in missing:
        result = github.create_label(name, repo=str(facts["repo"]), **_kw(_run))
        if result.ok:
            print(f"  created  {name}", file=stream)
        else:
            failed += 1
            print(f"  FAILED   {name} — {_short(result.output)}", file=sys.stderr)
    return 1 if failed else 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    config = None
    core_version = None
    state_paths: list[dict[str, object]] = []
    if args.path:
        try:
            config = cfg.load_config(args.path)
        except FileNotFoundError:
            print(f"no such config: {args.path}", file=sys.stderr)
            return 1
        except cfg.ConfigError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        core_version = config.core_version
        state_paths = _doctor_state_paths(args.root, config)

    latest = None if args.offline else _fetch_latest_pypi_version()
    # Probed only under --providers: one PATH lookup and one `--version` call per CLI
    # vendor, plus a single loopback request for Ollama. Cheap enough to ask for,
    # too expensive to run on every `keel doctor`.
    # `--registry` only means anything with `--providers`: the registry is read by
    # the probe and by nothing else. Before the flag existed, `doctor --registry X`
    # was an argparse error; accepting it and reading nothing would be the same
    # quiet mismatch #1130 is about, one flag further out — so it is said out loud.
    # On **stderr**: under `--json` this stream carries one JSON document and nothing
    # else, and the first cut printed the note to stdout, so
    # `keel doctor --registry X --json | jq` died on a note about a flag it did not
    # pass. A diagnostic that breaks the machine-readable output is a worse bug than
    # the one it warns about.
    if args.registry and not args.providers:
        _warn("note: --registry applies only with --providers; no registry was read")
    providers = (
        providerprobe.collect(config, registry_path=args.registry) if args.providers else None
    )
    # One `gh label list` per run, and only with a config: the labels to check are the
    # ones that config declares. `--offline` skips it like every other network read.
    policy_labels = _doctor_policy_labels(config, root=args.root, offline=args.offline)
    report = doctor.run_doctor(
        installed_version=__version__,
        latest_version=latest,
        adapter_markers=install.scan_adapter_markers(args.root),
        orphans=[o.as_dict() for o in _scan_orphans(args.root, include_unmanaged=False)],
        core_version=core_version,
        state_paths=state_paths,
        module_path=str(Path(__file__).resolve().parent),
        checkout_root=_doctor_checkout_root(args.root),
        python_toolchain=_doctor_python_toolchain(args.root, config),
        policy_labels=policy_labels,
        providers=providers,
        github_cli=_doctor_github_cli(root=args.root, offline=args.offline),
        agent_hosts=_doctor_agent_hosts(),
    )
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(doctor.render_report(report))
        if providers is not None:
            print()
            print(doctor.render_providers(providers))
    fixed = _doctor_fix_labels(args, config, policy_labels) if args.fix else 0
    if args.strict and report["status"] == "fail":
        return 1
    return fixed


def _delegate_config(args: argparse.Namespace):
    """The project config a delegate run needs, or ``None``.

    Only ``knobs.delegate_profiles`` matters here, so an absent or unreadable config is
    not fatal: the built-in vendors and the machine-level registry still resolve. A
    profile name simply will not be found, and the run fails with ``unknown-provider``
    naming what *is* known — which is the message an operator can act on.
    """
    path = args.path or str(Path(args.root) / ".keel" / "project.yaml")
    try:
        return cfg.load_config(path)
    except (FileNotFoundError, cfg.ConfigError):
        return None


def _delegate_plan(args: argparse.Namespace):
    """``(plan, failure)`` — exactly one of the two is ``None``."""
    registry = providers_mod.load_registry(args.registry)
    config = _delegate_config(args)
    if not args.child:
        # The registry is read-and-forgiven: a typo'd key or a clashing name is dropped
        # with a warning. `delegate run` was the one reader that never showed it, so an
        # ignored `args` or a project profile shadowing the entry went unseen (#1508).
        clashes = providers_mod.registry_clashes(registry, config)
        for message in (*registry.warnings, *clashes):
            print(f"keel: warning: {message}", file=sys.stderr)
    # Resolved here rather than in the planner, which is pure and whose output is a frozen
    # document: `abspath` reads this process's working directory, which is a property of
    # the invocation, not of the plan. It matters because a delegate may be *given* the
    # directory as an argument as well as started in it — agy's `--add-dir` — and a
    # relative path means something different to a child that is already inside it
    # (#1134).
    cwd = os.path.abspath(args.cwd) if args.cwd else args.cwd
    try:
        resolution = delegate.resolve_provider(config, registry, args.provider)
        plan = delegate.plan_run(
            resolution.provider,
            args.role,
            getattr(args, "prompt_file", None),
            cwd,
            args.timeout,
            args.effort,
            args.model or resolution.model,
            profile=resolution.profile,
            prompt=getattr(args, "prompt", None),
            quota_wait=getattr(args, "quota_wait", None),
        )
    except delegate.DelegateError as exc:
        failure = delegaterun.planning_failure(
            args.provider, args.role, code=exc.code, message=exc.message
        )
        return None, failure
    return plan, None


def _delegate_child_argv(args: argparse.Namespace, run_id: str) -> list[str]:
    """The command line the detached child runs — this same command, plus ``--_child``.

    ``sys.executable -m keel`` rather than a bare ``keel``: the child must be the *same*
    keel the parent is running, which for a source checkout or a virtualenv is not
    whatever the PATH resolves to.
    """
    argv = [
        sys.executable,
        "-m",
        "keel",
        "delegate",
        "run",
        "--provider",
        args.provider,
        "--role",
        args.role,
        "--root",
        args.root,
        "--run-id",
        run_id,
        "--timeout",
        str(args.timeout),
        "--_child",
    ]
    if getattr(args, "prompt_file", None):
        argv.extend(["--prompt-file", args.prompt_file])
    if getattr(args, "prompt", None):
        argv.extend(["--prompt", args.prompt])
    if getattr(args, "quota_wait", None) is not None:
        argv.extend(["--quota-wait", str(args.quota_wait)])
    for flag, value in (
        ("--cwd", args.cwd),
        ("--effort", args.effort),
        ("--model", args.model),
        ("--project", args.path),
        ("--registry", args.registry),
        ("--activity-run-id", args.activity_run_id),
    ):
        if value:
            argv += [flag, str(value)]
    return argv


def _cmd_delegate_run(args: argparse.Namespace) -> int:
    # Checked before anything runs: --_child names the state file the finished result is
    # written to, so without --run-id the delegate would do its whole (billable) job and
    # then raise on the way to recording it.
    if args.child and not args.run_id:
        print(
            json.dumps(
                _delegate_bad_run_id(args, "--_child requires --run-id"),
                indent=2,
                sort_keys=True,
            )
        )
        return 1
    plan, failure = _delegate_plan(args)
    if failure is not None:
        # `--print-argv` is checked first of all: it must have no side effect, so it never
        # records a failed run, and it wins over `--detach`.
        if args.detach and not args.child and not args.print_argv:
            # A plan that never became a run still gets a record (#1510): without one the
            # null fields read as a silent start and `delegate status` says nothing ran.
            # The run id is validated first, so a bad one records nothing.
            run_id = args.run_id or delegaterun.new_run_id()
            try:
                delegaterun.check_run_id(run_id)
            except delegaterun.RunIdError as exc:
                bad = _delegate_bad_run_id(args, str(exc))
                print(f"keel: error: {bad['error_code']}: {bad['error']}", file=sys.stderr)
                print(json.dumps(bad, indent=2, sort_keys=True))
                return 1
            print(f"keel: error: {failure['error_code']}: {failure['error']}", file=sys.stderr)
            failure = delegaterun.record_planning_failure(
                args.root, run_id, failure, provider=args.provider, role=args.role
            )
        elif not args.child:
            print(f"keel: error: {failure['error_code']}: {failure['error']}", file=sys.stderr)
        print(json.dumps(failure, indent=2, sort_keys=True))
        return 1
    if args.print_argv:
        print(json.dumps(plan.as_dict(), indent=2, sort_keys=True))
        return 0
    if args.detach:
        run_id = args.run_id or delegaterun.new_run_id()
        try:
            delegaterun.check_run_id(run_id)
        except delegaterun.RunIdError as exc:
            print(json.dumps(_delegate_bad_run_id(args, str(exc)), indent=2, sort_keys=True))
            return 1
        record = delegaterun.start_detached(
            _delegate_child_argv(args, run_id),
            root=args.root,
            run_id=run_id,
            timeout=args.timeout,
            provider=args.provider,
            role=args.role,
        )
        print(json.dumps(record, indent=2, sort_keys=True))
        return 0 if record["status"] == "running" else 1
    result = delegaterun.execute(plan)
    if args.activity_run_id:
        # Recorded by the process that made the call — the detached child included — so
        # the count reaches the run whether or not anyone waits for it (#1373).
        result["activity_usage"] = _record_delegate_usage(
            args, result, call_id=args.run_id or delegaterun.new_run_id()
        )
    if args.child:
        # The parent already wrote the `running` record; this is the authoritative
        # overwrite that `keel delegate wait` is blocking on.
        delegaterun.finish_detached(args.root, args.run_id, result)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["ok"] else 1


def _record_delegate_usage(args: argparse.Namespace, result: dict, *, call_id: str) -> str:
    """Add this call's reported token counts to ``--activity-run-id``'s record (#1373).

    Returns what happened, for the result document's ``activity_usage``: ``recorded``,
    ``no-usage`` (the vendor reported no usable counts — every CLI and Ollama run, and a
    hosted response without them), ``no-config``, ``no-record`` (nothing has stamped that
    run yet), ``busy`` (another writer held the record) or ``error``. Never raises: the
    delegate's answer is the product, and failing to count it must not cost the caller it.
    """
    usage = result.get("usage")
    if not usage:
        return "no-usage"
    config = _delegate_config(args)
    if config is None:
        return "no-config"
    try:
        return activity.record_delegate_usage(
            activity.record_path(args.root, config, args.activity_run_id),
            _lock_root(args.root),
            call_id=call_id,
            # The model the call was *made* with. An empty one is refused as an entry
            # (`error`) rather than priced under a name nobody chose.
            model=result.get("model") or "",
            prompt_tokens=usage["prompt_tokens"],
            completion_tokens=usage["completion_tokens"],
        )
    except (activity.ActivityError, OSError):
        return "error"


def _delegate_bad_run_id(args: argparse.Namespace, message: str) -> dict:
    return delegaterun.planning_failure(
        args.provider, args.role, code="bad-run-id", message=message
    )


def _cmd_delegate_wait(args: argparse.Namespace) -> int:
    result, error = delegaterun.wait(args.root, args.run_id, timeout=args.timeout)
    if error == "lost":
        # The run vanished; `wait` recorded why in the state file, so print that document
        # rather than a second, thinner story about the same event.
        print(json.dumps(result, indent=2, sort_keys=True))
        return 1
    if error is not None:
        print(
            json.dumps(
                {
                    "schema_version": delegaterun.SCHEMA_VERSION,
                    "ok": False,
                    "run_id": args.run_id,
                    "error_code": error,
                    "error": (
                        f"no delegate run {args.run_id!r} under {delegaterun.state_dir(args.root)}"
                        if error == "unknown-run"
                        else f"run {args.run_id!r} did not finish within {args.timeout}s"
                    ),
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if isinstance(result, dict) and result.get("ok") else 1


def _cmd_delegate_status(args: argparse.Namespace) -> int:
    # Status reaps too, on the same liveness + deadline test `wait` uses. Otherwise the
    # one view an operator opens *because* they are not waiting is the one that keeps
    # reporting a killed child as running.
    delegaterun.reap_abandoned(args.root)
    records = delegaterun.list_runs(args.root)
    if args.json:
        print(
            json.dumps(
                {
                    "schema_version": delegaterun.SCHEMA_VERSION,
                    "state_dir": str(delegaterun.state_dir(args.root)),
                    "runs": records,
                    "total": len(records),
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    if not records:
        print(f"no delegate runs under {delegaterun.state_dir(args.root)}")
        return 0
    for record in records:
        result = record.get("result") or {}
        if record.get("status") == "done":
            verdict = " ok" if result.get("ok") else " failed"
        elif record.get("status") == "crashed":
            verdict = f" {result.get('error_code', 'lost')}"
        else:
            verdict = ""
        print(
            f"{record.get('run_id')}  {record.get('status')}{verdict}  "
            f"pid={record.get('pid')}  started={record.get('started_at')}"
        )
    return 0


def _cmd_install_adapter(args: argparse.Namespace) -> int:
    if args.agent == "plugin":
        installed, skipped = install.install_plugin(args.root, force=args.force)
        _report_install("plugin", installed, skipped)
        print(
            f"{len(installed)} plugin command file(s) written under commands/ — "
            "install via /plugin marketplace add berkayturanci/keel; /plugin install keel"
        )
        return 0
    if args.agent == "site":
        installed, skipped = install.install_site_params(args.root, force=args.force)
        _report_install("site", installed, skipped)
        print(
            f"{len(installed)} site file(s) written — "
            f"{install.SITE_PARAMS_PATH} now matches the adapter frontmatter"
        )
        return 0
    if args.agent == "all":
        results = install.install_all(args.root, force=args.force)
    elif args.agent in install.TARGETS:
        results = {args.agent: install.install(args.agent, args.root, force=args.force)}
    else:
        print(
            f"unknown target {args.agent!r}; "
            f"valid: all, plugin, site, {', '.join(install.TARGETS)}",
            file=sys.stderr,
        )
        return 1
    total = 0
    for surface, (installed, skipped) in results.items():
        _report_install(surface, installed, skipped)
        total += len(installed)
    print(
        f"{total} adapter(s) installed — Claude: /keel:<command>; "
        f"other agents: keel-<command> skill (.agents/skills/)"
    )
    return 0


def _cmd_setup(args: argparse.Namespace) -> int:
    root = Path(args.root)
    target = root / ".keel" / "project.yaml"
    print(f"keel setup — {root}")

    if target.exists() and not args.force:
        print(f"  config       : using existing {target}")
        print("  extensions   : preserved (setup never deletes .keel/extensions/)")
    else:
        existed = target.exists()
        if existed:
            print(
                "warning: --force will replace .keel/project.yaml; "
                ".keel/extensions/ will not be touched",
                file=sys.stderr,
            )
        try:
            text, stack = _render_scaffolded_config(root, wizard=args.wizard)
        except ValueError as exc:
            print(f"  config       : failed ({exc})", file=sys.stderr)
            return 1
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        action = "overwrote" if existed else "wrote"
        print(f"  config       : {action} {target} (detected stack: {stack})")
        print("  extensions   : preserved (setup never deletes .keel/extensions/)")

    if workspace.ensure_runtime_gitignore(target.parent):
        print(
            f"  gitignore    : scaffolded {target.parent / workspace.GITIGNORE_NAME} "
            "(keeps runtime state out of git)"
        )

    agent = args.adapter_target
    if agent == "all":
        results = install.install_all(root, force=args.force)
    else:
        results = {agent: install.install(agent, root, force=args.force)}
    total = 0
    for surface, (installed, skipped) in results.items():
        _report_install(surface, installed, skipped)
        total += len(installed)
    print(
        f"  adapters     : {total} installed, "
        f"{sum(len(skipped) for _, skipped in results.values())} skipped"
    )

    try:
        config = cfg.load_config(target)
        loaded, _ = load_extensions(config, root, strict=True)
        plan = orch.build_plan(config, loaded)
    except (cfg.ConfigError, ExtensionError, gates.GateError) as exc:
        print(f"  validate     : failed ({exc})", file=sys.stderr)
        return 1

    print(f"  validate     : OK ({config.repo or '-'}, base {config.base_branch})")
    if "build" in config.gates and not config.knobs.build_gate_cmd:
        print(f"  build gate   : {_UNSET_BUILD_NOTE}")
    print("  plan         :")
    rendered = orch.render_plan(config, plan)
    for line in rendered.splitlines():
        print(f"    {line}")
    print("  next         : run /keel:ship <issue> or the matching keel-<command> skill.")
    return 0


def _cmd_adapter_status(args: argparse.Namespace) -> int:
    try:
        rows = install.adapter_status(args.agent, args.root)
    except KeyError:
        print(
            f"unknown target {args.agent!r}; valid: all, {', '.join(install.STATUS_TARGETS)}",
            file=sys.stderr,
        )
        return 1
    orphans = _scan_orphans(args.root, include_unmanaged=args.include_unmanaged)
    if args.json:
        payload = {
            "adapters": {
                surface: [
                    {
                        "surface": r.surface,
                        "name": r.name,
                        "path": r.path,
                        "status": r.status,
                        "detail": r.detail,
                    }
                    for r in statuses
                ]
                for surface, statuses in rows.items()
            },
            "orphans": [o.as_dict() for o in orphans],
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    _report_adapter_rows(rows)
    _report_orphan_rows(orphans)
    if orphans:
        stale = sum(1 for o in orphans if o.category == install.ORPHAN_STALE_MARKER)
        unmanaged = len(orphans) - stale
        print(
            f"  {len(orphans)} unmanaged keel-like file(s): "
            f"{stale} orphan (stale-marker), {unmanaged} unmanaged (no-marker) — advisory only"
        )
    if not args.include_unmanaged:
        print("  note: pass --include-unmanaged to also scan for marker-less command surfaces")
    return 0


def _cmd_update_adapter(args: argparse.Namespace) -> int:
    try:
        rows = install.update_adapters(args.agent, args.root, dry_run=args.dry_run)
    except KeyError:
        print(
            f"unknown target {args.agent!r}; valid: all, {', '.join(install.TARGETS)}",
            file=sys.stderr,
        )
        return 1
    _report_adapter_rows(rows)
    if args.dry_run:
        print("dry-run: no adapter files were written")
    return 0


def _cmd_sync(args: argparse.Namespace) -> int:
    args.agent = args.target
    print(f"keel sync — installed keel {__version__}")
    print("  package      : not upgraded by sync; upgrade keel-workflow with pip/pipx first")
    rc = _cmd_update_adapter(args)
    if rc == 0:
        orphans = _scan_orphans(args.root, include_unmanaged=False)
        if orphans:
            print(
                f"  orphans      : {len(orphans)} unmanaged keel-like file(s) found — "
                "run keel adapter-status for details"
            )
        print("  next         : run keel validate .keel/project.yaml --root .")
        print("  next         : run keel plan .keel/project.yaml --root .")
    return rc


def _parse_legacy_mapping(raw: str) -> tuple[str, str]:
    if "=" not in raw:
        raise argparse.ArgumentTypeError("use LEGACY=KEEL, for example ship=ship")
    legacy, command = (part.strip() for part in raw.split("=", 1))
    if not legacy or not command:
        raise argparse.ArgumentTypeError("legacy and keel command names must be non-empty")
    return legacy, command


def _cmd_install_legacy_wrappers(args: argparse.Namespace) -> int:
    matrix = Path(args.parity_matrix)
    if not matrix.exists():
        print(
            f"parity matrix not found: {matrix}; pass --parity-matrix after verifying rows",
            file=sys.stderr,
        )
        return 1
    ready_commands = install.parity_ready_commands(matrix.read_text(encoding="utf-8"))
    mappings = (
        dict(args.command)
        if args.command
        else {command: command for command in sorted(ready_commands)}
    )
    try:
        if args.agent == "all":
            results = install.install_all_legacy_wrappers(
                args.root,
                mappings=mappings,
                ready_commands=ready_commands,
                force=args.force,
            )
        elif args.agent in install.LEGACY_TARGETS:
            results = {
                args.agent: install.install_legacy_wrappers(
                    args.agent,
                    args.root,
                    mappings=mappings,
                    ready_commands=ready_commands,
                    force=args.force,
                )
            }
        else:
            print(
                f"unknown target {args.agent!r}; valid: all, {', '.join(install.LEGACY_TARGETS)}",
                file=sys.stderr,
            )
            return 1
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    total = 0
    for surface, (installed, skipped) in results.items():
        _report_install(f"legacy-{surface}", installed, skipped)
        total += len(installed)
    print(f"{total} legacy wrapper(s) installed — legacy commands now delegate to /keel:<command>")
    return 0


def _capability_requirement(
    command: str,
    config: cfg.ProjectConfig,
    loaded: dict[str, list],
    *,
    pr: int | None = None,
) -> runtime.CapabilityRequirement:
    return runtime.build_capability_requirement(command, config, loaded, pr=pr)


def _swarm_overrides(args: argparse.Namespace) -> swarm.AssignmentOverrides:
    """The per-run staffing every swarm subcommand resolves its clusters with.

    Read the same way in all three, so ``swarm-plan`` shows the team ``swarm-run`` will
    actually dispatch and ``swarm-land`` verifies the same one.
    """
    return swarm.AssignmentOverrides(
        delegate=getattr(args, "delegate", None),
        review_delegates=tuple(getattr(args, "review_delegate", None) or ()),
        effort=getattr(args, "effort", None),
        team_profile=getattr(args, "team_profile", None),
        reviewers=getattr(args, "reviewers", None),
        host_agent=getattr(args, "host_agent", None) or agents.HOST_DEFAULT,
    )


def _swarm_issue_numbers(args: argparse.Namespace) -> list[int]:
    """``--issues`` then ``--issue``, first occurrence kept; a non-number part is skipped."""
    nums: list[int] = []
    if args.issues:
        for part in args.issues.split(","):
            part = part.strip().lstrip("#")
            if part.isdigit():
                nums.append(int(part))
    nums.extend(args.issue)
    return list(dict.fromkeys(nums))


def _read_swarm_issue(num: int, root: str) -> tuple[tuple[str, str, tuple[str, ...]] | None, str]:
    """One issue's ``(title, body, labels)`` from the host, or ``None`` and the reason.

    The one ``gh issue view`` a swarm command makes per issue. Fail-soft: a missing
    ``gh``, no auth, no network or an unparseable reply all come back as ``None``, and
    the caller plans that issue as :data:`keel.swarm.SCOPE_ANY` — never as disjoint.
    """
    result = github.issue_facts(num, cwd=root, fields="title,body,labels")
    if not result.ok:
        lines = (result.stderr or result.output or "").strip().splitlines()
        return None, (lines[0] if lines else f"exit {result.code}")
    facts = swarm.issue_facts_from_json(result.stdout)
    return facts, ("" if facts is not None else "the reply was not a JSON object")


def _swarm_issue_scopes(
    args: argparse.Namespace, config: cfg.ProjectConfig
) -> list[swarm.IssueScope] | None:
    """Each named issue's own scope, read the same way by swarm-plan, -run and -land (#1274).

    Every issue is read from the host once (:func:`_read_swarm_issue`), and its scope is
    resolved from what *that* issue says, with ``--issue-scope N=…`` winning
    (:func:`keel.swarm.extract_issue_scope`). The one-issue flags (``--issue-title``,
    ``--issue-body``, ``--issue-label``, ``--declared-file``) describe a single issue:
    they are refused beside several, because handing the same text to every issue is
    exactly the bug that made every plan either all-parallel or all-serial.

    Warnings go to stderr: an issue that could not be read, and every issue planned as
    ``*`` because nothing described it. Returns ``None`` after printing a usage error.
    """
    issues = _swarm_issue_numbers(args)
    labels = _issue_labels(args)
    shared = bool(args.issue_title or args.issue_body or args.declared_file or labels)
    overrides: dict[int, list[str]] = {}
    for num, globs in args.issue_scope:
        overrides.setdefault(num, []).extend(globs)
    stray = sorted(set(overrides) - set(issues))
    if stray:
        print(
            "--issue-scope names "
            + ", ".join(f"#{n}" for n in stray)
            + ", which --issues/--issue do not; name the issue there too",
            file=sys.stderr,
        )
        return None
    if not issues:
        if not shared:
            return []
        return [
            swarm.extract_issue_scope(
                1,
                title=args.issue_title or "",
                body=args.issue_body or "",
                labels=labels,
                declared_files=args.declared_file,
                config=config,
            )
        ]
    if shared and len(issues) > 1:
        print(
            "--issue-title/--issue-body/--issue-label/--declared-file describe one issue, "
            f"and {len(issues)} were named; give each its scope with --issue-scope N=glob "
            "or a 'Scope:' line in the issue itself",
            file=sys.stderr,
        )
        return None
    scopes: list[swarm.IssueScope] = []
    for num in issues:
        facts, reason = _read_swarm_issue(num, args.root)
        if facts is None:
            print(f"swarm: could not read issue #{num} ({reason})", file=sys.stderr)
            facts = ("", "", ())
        title, body, issue_labels = facts
        scope = swarm.extract_issue_scope(
            num,
            title=args.issue_title or title,
            body=args.issue_body or body,
            labels=(*issue_labels, *labels),
            declared_files=args.declared_file,
            config=config,
            scope=overrides.get(num),
        )
        if scope.scope_source == "default":
            print(
                f"swarm: issue #{num} declares no scope, so it is planned as "
                f"'{swarm.SCOPE_ANY}' and conflicts with every other issue — add a "
                f"'Scope:' line to the issue or pass --issue-scope {num}=<glob>",
                file=sys.stderr,
            )
        scopes.append(scope)
    return scopes


def _cmd_swarm_plan(args: argparse.Namespace) -> int:
    try:
        config = cfg.load_config(args.path)
    except FileNotFoundError:
        print(f"no such config: {args.path}", file=sys.stderr)
        return 1
    except cfg.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    scopes = _swarm_issue_scopes(args, config)
    if scopes is None:
        return 1

    overrides = _swarm_overrides(args)
    plan = swarm.build_swarm_plan(
        scopes,
        swarm_id=args.swarm_id,
        config=config,
        overrides=overrides,
        # The seventh resolver (#1066). A swarm scores each cluster's tier *and* its
        # difficulty band while it partitions, so neither can be named before the plan
        # exists — but every cluster in it resolves a bench, and without this a panel
        # project's tier-3 cluster published `review_panel: jury` while the child `keel
        # ship` launched on the same machine seated three host reviewers. The `--team`
        # profile is known, and carries its own `review`, so it goes with the question.
        jury_availability=providerprobe.jury_availability_for_any_tier(
            config, profile=overrides.team_profile
        ),
    )

    if args.json:
        print(json.dumps(plan.to_dict(), indent=2))
    elif args.tree:
        print(swarm.render_swarm_plan_tree(plan))
    else:
        print(swarm.render_swarm_plan_text(plan))
    return 0


def _cmd_swarm_status(args: argparse.Namespace) -> int:
    try:
        cfg.load_config(args.path)
    except FileNotFoundError:
        print(f"no such config: {args.path}", file=sys.stderr)
        return 1
    except cfg.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    if args.orphans or args.clean:
        return _swarm_status_leftovers(args)

    # The newest run's *state* file: a plan file beside it names no run (#1275).
    swarm_id = args.swarm_id or swarm.latest_swarm_id(args.root)

    state = swarm.load_swarm_state(swarm_id, root=args.root) if swarm_id else None
    state_file = Path(args.root) / ".keel" / "state" / "swarm" / f"{swarm_id}.json"
    # Three answers, and only "nothing in flight" is a clean one when nothing was asked
    # for. The command exited 0 for all of them and `--json` printed `{}` for both "no
    # run" and "unreadable", so it could not gate anything (#1280).
    error_code: str | None = None
    message = ""
    if swarm_id and state is None and state_file.exists():
        # A run that exists but cannot be read is not "no run": say which file, so the
        # recovery tool does not tell an operator nothing is in flight (#1273).
        error_code = "unreadable-state"
        message = (
            f"swarm state {state_file} is not the shape keel writes, or cannot be read; "
            "inspect or remove it"
        )
    elif swarm_id and state is None:
        # Reached through `--swarm-id` (or a file removed between the glob and the
        # load). The operator asked for one run, and "nothing in flight" would be an
        # answer about a question they did not ask.
        error_code = "unknown-swarm"
        message = f"no swarm run {swarm_id!r}: {state_file} does not exist"

    if error_code is not None:
        print(message, file=sys.stderr)
        if args.json:
            # The shape `keel delegate wait` reports a failed lookup in: an object with
            # `error_code` + `error`, never the `{}` that means "no run".
            print(
                json.dumps(
                    {"swarm_id": swarm_id, "error_code": error_code, "error": message},
                    indent=2,
                    sort_keys=True,
                )
            )
        return 1

    # A running worker's elapsed time is measured to now, read here at the edge (#1280).
    now = _now_iso()
    if args.json:
        print(json.dumps(swarm.swarm_status_payload(state, now=now) if state else {}, indent=2))
    else:
        print(swarm.render_swarm_status_dashboard(state, now=now))
    return 0


def _swarm_status_leftovers(args: argparse.Namespace) -> int:
    """``swarm-status --orphans`` / ``--clean``: what swarm runs left behind (#1278).

    Lists every worktree, directory and branch under keel's own swarm paths
    (``.keel/worktrees/<swarm_id>/<cluster_id>``) and branch namespace
    (``swarm/<swarm_id>/<cluster_id>``) — of every run, or of ``--swarm-id`` — with what
    ``--clean`` does to each and why; ``--clean`` then removes the ones marked ``remove``.
    Exit 1 when git cannot list them or a removal fails.
    """
    from . import swarm_runtime

    leftovers, error = swarm_runtime.find_swarm_leftovers(args.root, swarm_id=args.swarm_id)
    if error:
        print(f"swarm-status: {error}", file=sys.stderr)
        if args.json:
            print(json.dumps({"error_code": "git-failed", "error": error}, indent=2))
        return 1
    removed: list[swarm_worker.SwarmLeftover] = []
    failed: list[tuple[swarm_worker.SwarmLeftover, str]] = []
    if args.clean:
        removed, failed = swarm_runtime.clean_swarm_leftovers(args.root, leftovers)
    if args.json:
        payload = {
            "swarm_id": args.swarm_id,
            "cleaned": bool(args.clean),
            "leftovers": [x.to_dict() for x in leftovers],
            "removed": [x.to_dict() for x in removed],
            "failed": [{**x.to_dict(), "error": why} for x, why in failed],
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        scope = f"swarm run {args.swarm_id}" if args.swarm_id else "every swarm run"
        print(f"keel swarm leftovers — {scope}")
        if not leftovers:
            print("  nothing: no swarm worktree, directory or branch is left behind")
        for x in leftovers:
            where = f"{x.swarm_id}/{x.cluster_id}" if x.cluster_id else x.swarm_id
            print(f"  {x.action:<6} {x.kind:<12} {where}  {x.target}")
            print(f"         {x.reason}")
        if args.clean:
            print(f"  removed {len(removed)}, failed {len(failed)}")
            for x, why in failed:
                print(f"  failed {x.kind} {x.target}: {why}")
        elif any(x.action == "remove" for x in leftovers):
            print("  --clean removes the ones marked remove")
    return 1 if failed else 0


def _now_iso() -> str:
    """The current UTC time, ISO 8601 — read at the edge, like :func:`_today`."""
    import datetime

    return datetime.datetime.now(datetime.UTC).isoformat()


def _swarm_run_consent(
    args: argparse.Namespace, config: cfg.ProjectConfig
) -> tuple[swarm_worker.ConsentDelegation | None, str]:
    """The operator's consent for a live swarm run, as a delegation, or the refusal.

    Obtained exactly as every live keel command obtains it — ``--approve-scope`` /
    ``--operator``, or ``KEEL_APPROVE_SCOPE`` + ``KEEL_OPERATOR`` / ``automation`` under
    ``consent_mode: standing`` — over the mutations a live worker performs
    (:data:`keel.swarm_worker.WORKER_SIDE_EFFECTS`). Checked before any issue is read, so
    a refused run reads nothing and starts nothing. The delegation names no run or cluster
    yet; :func:`_cmd_swarm_run` fills both in once the plan exists (#1400).
    """
    try:
        approved, source, operator, mode = _approved_consent(args, config, True)
        contract = consent.build_consent_contract(
            command="swarm-run",
            side_effects=swarm_worker.WORKER_SIDE_EFFECTS,
            dry_run=False,
            approved_scopes=approved,
            approval_source=source,
            mode=mode,
            operator=operator,
            target=f"{args.root} (one branch and one pull request per swarm cluster)",
        )
    except ValueError as exc:
        return None, str(exc)
    return swarm_worker.delegate_consent(contract, swarm_id="", cluster_ids=())


def _swarm_run_live(
    args: argparse.Namespace,
    config: cfg.ProjectConfig,
    plan: swarm.SwarmPlan,
    delegation: swarm_worker.ConsentDelegation,
    ledger_path: Path,
):
    """``(LiveRun, [])``, or ``(None, refusals)`` naming each cluster keel cannot dispatch.

    Every cluster's implementer seat is planned before any worker starts, so a seat keel
    cannot run as a worker (a host subagent, a transport that cannot edit a worktree) stops
    the whole run up front rather than one worker after the others have pushed.
    """
    from . import swarm_runtime

    root = Path(args.root).resolve()
    registry = providers_mod.load_registry()
    clusters = [c for wave in plan.waves for c in wave.clusters]
    dispatches: dict[str, delegate.RunPlan] = {}
    refusals: list[str] = []
    for cluster in clusters:
        run_plan, reason = swarm_worker.plan_implementer(
            cluster.assignment,
            config=config,
            registry=registry,
            prompt_path=str(
                swarm_runtime.build_brief_path(plan.swarm_id, cluster.cluster_id, root)
            ),
            cwd=str(swarm_runtime.build_worktree_path(plan.swarm_id, cluster.cluster_id, root)),
        )
        if run_plan is None:
            refusals.append(f"{cluster.cluster_id}: {reason}")
        else:
            dispatches[cluster.cluster_id] = run_plan
    if refusals:
        return None, refusals
    live = swarm_runtime.LiveRun(
        consent=delegation.for_run(plan.swarm_id, (c.cluster_id for c in clusters)),
        dispatches=dispatches,
        issue_scopes=plan.issue_scopes,
        seat_sources={c.cluster_id: c.assignment["implementer"]["source"] for c in clusters},
        ledger_path=ledger_path,
        config=config,
    )
    return live, []


def _record_swarm_delegation(delegation: swarm_worker.ConsentDelegation, ledger_path: Path) -> str:
    """Append the run's ``delegated`` consent record (#1400); ``""`` once written, else why.

    Written before any worker starts, and the run is refused when it cannot be: a live run
    whose delegation is not on the record would leave every cluster pull request with no
    consent ``keel consent-verify`` can read.
    """
    try:
        ledger.append_record(
            ledger_path,
            ledger.build_consent_delegation_record(delegation.to_dict(), recorded_at=_now_iso()),
        )
    except (OSError, ledger.LedgerError) as exc:
        return f"the consent delegation could not be written to the run ledger {ledger_path}: {exc}"
    return ""


def _cmd_swarm_run(args: argparse.Namespace) -> int:
    try:
        config = cfg.load_config(args.path)
    except FileNotFoundError:
        print(f"no such config: {args.path}", file=sys.stderr)
        return 1
    except cfg.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    # A live worker implements its cluster through the cluster's implementer seat, commits,
    # runs the gates, pushes and opens a pull request (#1400) — under the operator's
    # consent, which the parent obtains here and hands to each worker explicitly.
    delegation: swarm_worker.ConsentDelegation | None = None
    if args.live:
        delegation, reason = _swarm_run_consent(args, config)
        if delegation is None:
            print(f"swarm-run --live is refused: {reason}", file=sys.stderr)
            return 1

    scopes = _swarm_issue_scopes(args, config)
    if scopes is None:
        return 1

    overrides = _swarm_overrides(args)
    plan = swarm.build_swarm_plan(
        scopes,
        swarm_id=args.swarm_id,
        config=config,
        overrides=overrides,
        # The seventh resolver (#1066). A swarm scores each cluster's tier *and* its
        # difficulty band while it partitions, so neither can be named before the plan
        # exists — but every cluster in it resolves a bench, and without this a panel
        # project's tier-3 cluster published `review_panel: jury` while the child `keel
        # ship` launched on the same machine seated three host reviewers. The `--team`
        # profile is known, and carries its own `review`, so it goes with the question.
        jury_availability=providerprobe.jury_availability_for_any_tier(
            config, profile=overrides.team_profile
        ),
    )

    from . import swarm_runtime

    live = None
    if delegation is not None:
        try:
            ledger_path = ledger.resolve_path(args.root, config)
        except ledger.LedgerError as exc:
            print(f"swarm-run --live is refused: {exc}", file=sys.stderr)
            return 1
        live, refusals = _swarm_run_live(args, config, plan, delegation, ledger_path)
        if live is None:
            print(
                "swarm-run --live is refused: keel cannot dispatch every cluster's "
                "implementer seat, and no worker starts until it can:",
                file=sys.stderr,
            )
            for refusal in refusals:
                print(f"  {refusal}", file=sys.stderr)
            return 1
        # The consent the workers are handed is on the record before any of them starts:
        # in the run ledger, where consent-verify reads it (#1400), not only in the state.
        if why := _record_swarm_delegation(live.consent, ledger_path):
            print(f"swarm-run --live is refused: {why}", file=sys.stderr)
            return 1
        print(f"swarm-run: consent delegation recorded in {ledger_path}", file=sys.stderr)

    # The plan this run executes, beside its state, so `swarm-land` lands exactly these
    # waves rather than whatever the issues plan into by then (#1275). Written before the
    # run starts, so the state — rewritten throughout the run — is always the newer file.
    plan_file = swarm.save_swarm_plan(plan, root=args.root)
    print(f"swarm-run: plan persisted to {plan_file}", file=sys.stderr)

    result = swarm_runtime.run_swarm_orchestration(
        plan,
        project_yaml=args.path,
        root=args.root,
        dry_run=not args.live,
        live=live,
        max_workers=args.max_workers,
        base_branch=config.base_branch,
        # The child runs the gate suite even dry, so its budget is the project's own
        # gate + jury budgets unless the operator names one (#1279).
        timeout_s=(
            args.worker_timeout
            if args.worker_timeout is not None
            else swarm.worker_timeout_s(config)
        ),
    )

    if args.json:
        print(json.dumps({**result.to_dict(), "plan_file": str(plan_file)}, indent=2))
    elif args.tree:
        print(swarm.render_swarm_plan_tree(plan))
        print("")
        print(swarm.render_swarm_run_result(result))
    else:
        print(swarm.render_swarm_run_result(result))

    return 0 if result.status == "success" else 1


def _swarm_land_find_pull_request(
    args: argparse.Namespace, config: cfg.ProjectConfig
) -> Callable[[str, int | None], Any]:
    """How ``swarm-land`` finds a cluster's pull request (#1287).

    The number ``swarm-run`` recorded for the cluster, confirmed open against the
    cluster's branch and the configured base with ``gh pr view``; with no record, the one
    open pull request ``gh pr list --head <branch>`` names. Every failure to read the host
    holds the cluster with the reason — never lands it on a guess.
    """
    from . import swarm_landing

    def find(branch: str, recorded: int | None) -> swarm_landing.PullRequestLookup:
        if recorded is not None:
            argv = [
                "gh",
                "pr",
                "view",
                str(recorded),
                "--json",
                "number,state,headRefName,baseRefName",
            ]
        else:
            argv = [
                "gh",
                "pr",
                "list",
                "--head",
                branch,
                "--base",
                config.base_branch,
                "--state",
                "all",
                "--json",
                "number,state",
            ]
        res = run_argv(argv, cwd=args.root)
        if not res.ok:
            return swarm_landing.PullRequestLookup(
                None, f"PR lookup failed: {res.output.strip()[:120] or f'exit {res.code}'}"
            )
        try:
            reply = json.loads(res.stdout or "null")
        except json.JSONDecodeError:
            return swarm_landing.PullRequestLookup(None, "PR lookup returned invalid JSON")
        if recorded is not None:
            return swarm_landing.pull_request_from_view(
                recorded, reply, branch=branch, base_branch=config.base_branch
            )
        return swarm_landing.pull_request_from_list(reply, branch=branch)

    return find


def _swarm_land_merge(args: argparse.Namespace, swarm_id: str) -> Callable[[int, str, bool], Any]:
    """Hand one cluster's pull request to ``keel merge`` — the same function, not a copy.

    The argv is parsed by ``keel merge``'s own parser, so every default the command has
    (squash, the transport, the evidence flags) is the one a cluster gets, and
    :func:`_cmd_merge` runs it: window, lock, CI, evidence, gates-pass, head pin, drift.
    Only the report differs — the payload goes to a sink instead of stdout, so
    ``swarm-land`` can report every cluster in one output (#1287).
    """
    from . import swarm_landing

    def merge(pr: int, cluster_id: str, dry_run: bool) -> swarm_landing.ClusterMerge:
        argv = [
            "merge",
            args.path,
            "--root",
            args.root,
            "--pr",
            str(pr),
            "--owner",
            f"swarm-land-{swarm_id}-{cluster_id}",
            "--transport",
            args.transport,
        ]
        for approved in args.approve_scope:
            argv.extend(("--approve-scope", approved))
        if args.operator:
            argv.extend(("--operator", args.operator))
        if args.consent_mode:
            argv.extend(("--consent-mode", args.consent_mode))
        if dry_run:
            argv.append("--dry-run")
        merge_args = build_parser().parse_args(argv)
        sink: list[dict[str, object]] = []
        merge_args.merge_sink = sink
        code = _cmd_merge(merge_args)
        return swarm_landing.merge_outcome(code, sink[-1] if sink else None)

    return merge


def _swarm_post_closure(
    owner_repo: str,
    *,
    kind: str,
    number: int,
    body: str,
    run_id: str,
    transport_name: str,
    cwd: str,
) -> tuple[str, str]:
    """Post one closure comment the way ``keel post-comment`` does; ``(action, error)``.

    ``action`` is ``posted``, or ``edited`` when this run's closure comment is already there
    (matched by marker and run id), and ``error`` is empty; on a failure ``action`` is empty
    and ``error`` says why.
    """
    try:
        payload, error = _post_artifact_comment(
            owner_repo,
            target_kind=kind,
            target_number=number,
            artifact="closure-comment",
            marker=closure.COMMENT_MARKER,
            body=body,
            run_id=run_id,
            transport_name=transport_name,
            dry_run=False,
            cwd=cwd,
        )
    except ValueError as exc:
        return "", str(exc)
    if error is not None:
        return "", error
    return str(payload.get("action")), ""


def _swarm_issue_closed(owner_repo: str, number: int, *, cwd: str) -> bool:
    """Whether issue ``number`` is closed already; ``False`` when it cannot be read.

    An unreadable state is tried as open: closing a closed issue changes nothing, and a
    reader that guessed "closed" would leave an open one open.
    """
    try:
        issue = _gh_json(["repos", owner_repo, "issues", str(number)], cwd=cwd)
    except ValueError:
        return False
    return issue.get("state") == "closed"


def _pull_request_title(number: int, *, cwd: str) -> str:
    """The pull request's title, or ``""`` when the host does not give one.

    :func:`keel.evidence.verdict_reviewers` uses it for the same novelty check the
    merge gate does. A failed or unreadable reply leaves the title blank rather than
    holding the closure: the gate already refused a title restatement before landing.
    """
    result = run_argv(["gh", "pr", "view", str(number), "--json", "title"], cwd=cwd)
    if not result.ok:
        return ""
    try:
        payload = json.loads(result.stdout or "{}")
    except json.JSONDecodeError:
        return ""
    if not isinstance(payload, dict):
        return ""
    title = payload.get("title")
    return title if isinstance(title, str) else ""


def _swarm_land_close(
    args: argparse.Namespace, config: cfg.ProjectConfig, swarm_id: str
) -> Callable[[swarm.SwarmCluster, int, Any], swarm.ClusterClosure]:
    """How ``swarm-land --live`` closes a cluster it merged — ``/keel:ship``'s s11–s12 (#1422).

    The same artifacts by the same code paths: the ``keel.closure-comment.v1`` comment,
    rendered by :func:`keel.closure.render_closure_comment` from a ``ship_run`` record and
    posted through ``keel post-comment``'s function — to the pull request, then to each of the
    cluster's issues — and then each issue closed as completed.

    The record is the one ``keel merge`` accepted the gates-pass from for the merged head,
    re-recorded as the landing (:func:`keel.swarm_landing.landing_record`) and appended to the
    run ledger, so ``evidence-verify`` finds the comment equal to its record's render and
    ``close-order`` finds the close attested by a merge. Under the operator's consent for
    :data:`keel.swarm_landing.LANDING_SIDE_EFFECTS` — what the merge needed, and ``github``.

    Idempotent: a landing record already appended for the head is rendered from, not
    appended again; a closure comment of this run already on a target is edited in place;
    an issue already closed is left as it is. Anything that cannot be done is a warning,
    and nothing the merge did is undone.
    """
    from . import swarm_landing

    def close(cluster: swarm.SwarmCluster, pr: int, merged: Any) -> swarm.ClusterClosure:
        issues = tuple(cluster.issues)

        def left_open(why: str) -> swarm.ClusterClosure:
            return swarm.ClusterClosure(
                cluster.cluster_id,
                pr,
                issues,
                warnings=(
                    f"PR #{pr} merged, but no closure was posted and its issues are open: {why}",
                ),
            )

        try:
            scopes, source, operator, mode = _approved_consent(args, config, True)
        except ValueError as exc:
            return left_open(str(exc))
        operator_consent = consent.build_consent_contract(
            command="swarm-land",
            side_effects=swarm_landing.LANDING_SIDE_EFFECTS,
            dry_run=False,
            approved_scopes=scopes,
            approval_source=source,
            mode=mode,
            operator=operator,
            target=f"PR #{pr}",
        )
        consent_ok, consent_message = consent.assert_operator_consent(operator_consent)
        if not consent_ok:
            return left_open(consent_message)
        transport = github_transport.resolve(runtime.detect(args.root))
        if not transport.supports("comments"):
            return left_open(f"the {transport.name} transport cannot post comments")
        try:
            owner_repo = _owner_repo(config)
            ledger_path = ledger.resolve_path(args.root, config)
            records = ledger.read_records(ledger_path, warn=_ledger_warning)
            pr_comments = _gh_json_list(
                ["repos", owner_repo, "issues", str(pr), "comments"], cwd=args.root
            )
        except (OSError, ValueError) as exc:
            return left_open(str(exc))
        _, prior = ledger.gates_pass_for_head(records, pr, merged.head_sha, merged.covered_heads)
        if prior is None:
            return left_open(
                "the run ledger has no gates-pass record for the merged head "
                f"{merged.head_sha or '(unknown)'} to render the closure comment from"
            )
        record = prior
        if not swarm_landing.is_landing_record(prior):
            built = swarm_landing.landing_record(
                prior,
                head_sha=merged.head_sha,
                reviewers=evidence.verdict_reviewers(
                    pr_comments,
                    head_sha=merged.head_sha,
                    covered_heads=merged.covered_heads,
                    pr_title=_pull_request_title(pr, cwd=args.root),
                ),
                run_context=ledger.build_run_context(
                    host_agent=_swarm_overrides(args).host_agent,
                    transport=transport.name,
                    consent_status=operator_consent["status"],
                    consent_scopes=operator_consent["effective_approved_scope"],
                ),
            )
            try:
                record = ledger.sanitize_record(built, config)
                ledger.append_record(ledger_path, record)
            except (OSError, ValueError) as exc:
                return left_open(f"the landing could not be recorded in the run ledger: {exc}")

        body = closure.render_closure_comment(record)
        run_id = review.closure_run_id(swarm_worker.provenance_run_id(swarm_id, cluster.cluster_id))
        posted: list[tuple[str, int, str]] = []
        warnings: list[str] = []
        for kind, number in (("pr", pr), *(("issue", issue) for issue in issues)):
            action, error = _swarm_post_closure(
                owner_repo,
                kind=kind,
                number=number,
                body=body,
                run_id=run_id,
                transport_name=transport.name,
                cwd=args.root,
            )
            if error:
                target = swarm.closure_target(kind, number)
                warnings.append(f"the closure comment on {target} was not posted: {error}")
            else:
                posted.append((kind, number, action))
        closed: list[int] = []
        already: list[int] = []
        for issue in issues:
            if _swarm_issue_closed(owner_repo, issue, cwd=args.root):
                already.append(issue)
                continue
            res = github.close_issue(issue, cwd=args.root, repo=owner_repo, reason="completed")
            if res.ok:
                closed.append(issue)
            else:
                why = res.output.strip()[:200] or f"exit {res.code}"
                warnings.append(f"issue #{issue} could not be closed: {why}")
        return swarm.ClusterClosure(
            cluster.cluster_id,
            pr,
            issues,
            closure_posted=tuple(posted),
            closed_issues=tuple(closed),
            already_closed=tuple(already),
            warnings=tuple(warnings),
        )

    return close


def _swarm_land_plan(
    args: argparse.Namespace, config: cfg.ProjectConfig, swarm_id: str | None
) -> tuple[swarm.SwarmPlan | None, str, tuple[str, ...]]:
    """The plan ``swarm-land`` lands, where it came from, and how the issues drifted (#1275).

    The plan ``swarm-run`` persisted for ``swarm_id`` wins: it is what ran, so its waves
    are the ones with branches. Named issues are then only compared against it, and any
    difference is a warning, never a switch. Only with no persisted plan are the waves
    re-planned from the issues — the pre-#1275 behaviour — and stderr says so, because a
    re-plan can partition differently from the run. A persisted plan keel cannot read is
    refused: re-planning around it would be that silent switch.

    ``(plan, "persisted" | "re-planned", drift)``, or ``(None, "", ())`` after printing why
    there is nothing to land.
    """
    try:
        persisted = swarm.load_swarm_plan(swarm_id, root=args.root) if swarm_id else None
    except swarm.SwarmPlanError as exc:
        print(f"swarm-land: refusing the persisted plan: {exc}", file=sys.stderr)
        return None, "", ()

    scopes = _swarm_issue_scopes(args, config)
    if scopes is None:
        return None, "", ()

    if persisted is not None:
        print(
            "swarm-land: landing the plan swarm-run persisted at "
            f"{swarm.swarm_plan_path(persisted.swarm_id, args.root)}",
            file=sys.stderr,
        )
        drift: tuple[str, ...] = ()
        if scopes:
            # Staffing is not compared, so the re-plan needs no provider probe.
            current = swarm.build_swarm_plan(scopes, swarm_id=persisted.swarm_id, config=config)
            drift = swarm.swarm_plan_drift(persisted, current)
        if drift:
            print(
                "swarm-land: warning: the issues now plan differently from the run; "
                "landing the persisted plan (what ran):",
                file=sys.stderr,
            )
            for line in drift:
                print(f"  {line}", file=sys.stderr)
        return persisted, "persisted", drift

    if not scopes:
        # With no scope there is no plan and so no wave; the command used to report
        # `status: failed` for that, the same words as every cluster failing (#1279).
        print(
            "swarm-land needs the wave's issues: pass --issues/--issue (or the scope "
            "flags) the run was planned with, or --swarm-id of a run whose plan "
            "swarm-run persisted",
            file=sys.stderr,
        )
        return None, "", ()

    overrides = _swarm_overrides(args)
    plan = swarm.build_swarm_plan(
        scopes,
        swarm_id=swarm_id,
        config=config,
        overrides=overrides,
        jury_availability=providerprobe.jury_availability_for_any_tier(
            config, profile=overrides.team_profile
        ),
    )
    where = (
        f"swarm {swarm_id!r} ({swarm.swarm_plan_path(swarm_id, args.root)})"
        if swarm_id
        else "any swarm run under this root"
    )
    print(
        f"swarm-land: no plan persisted for {where}; re-planned from the issues, so the "
        "waves may not be the ones the run executed",
        file=sys.stderr,
    )
    return plan, "re-planned", ()


def _cmd_swarm_land(args: argparse.Namespace) -> int:
    try:
        config = cfg.load_config(args.path)
    except FileNotFoundError:
        print(f"no such config: {args.path}", file=sys.stderr)
        return 1
    except cfg.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    # The newest run's *state* file: a plan file beside it names no run (#1275).
    swarm_id = args.swarm_id or swarm.latest_swarm_id(args.root)
    plan, plan_source, plan_drift = _swarm_land_plan(args, config, swarm_id)
    if plan is None:
        return 1

    from . import swarm_landing

    if not config.knobs.swarm_review_evidence:
        # Landing is `keel merge` now (#1287), and its evidence gate has no opt-out, so
        # the knob that used to skip review at landing skips nothing. Said out loud, so
        # nobody reads the configured `false` as still being in effect.
        print(
            "swarm-land: knobs.swarm_review_evidence: false has no effect — each cluster "
            "lands through keel merge, whose evidence gate always applies",
            file=sys.stderr,
        )

    result = swarm_landing.land_wave_clusters(
        plan,
        wave_index=args.wave,
        root=args.root,
        dry_run=not args.live,
        find_pull_request=_swarm_land_find_pull_request(args, config),
        merge_pull_request=_swarm_land_merge(args, plan.swarm_id),
        close_cluster=_swarm_land_close(args, config, plan.swarm_id),
    )

    if args.json:
        payload = {**result.to_dict(), "plan_source": plan_source, "plan_drift": list(plan_drift)}
        print(json.dumps(payload, indent=2))
    else:
        print(swarm.render_swarm_landing_result(result))

    # One exit contract for both modes: 0 only when the wave would land clean.
    #
    # The dry run used to exit 0 whenever anything was held, so a preview's
    # `partial_failure` always returned success. The CHANGELOG
    # claimed non-zero for `swarm-land` as well as `swarm-run`; measured, it was
    # true of `--live` only (#931).
    #
    # Resolved toward the preview being useful rather than the claim being
    # softened. A preview exists so a caller can gate on it, and "this wave would
    # be held" is not a pass — reporting one is the same fail-open shape as a gate
    # that green-lights a check it never performed (#933).
    return 0 if result.status == "success" and not result.held_clusters else 1


def _swarm_review_consent(args: argparse.Namespace, config: cfg.ProjectConfig) -> str:
    """Why a live ``swarm-review`` may not start; ``""`` when the operator approved it (#1423).

    Asked before the plan is read, so a refused run reads, runs and posts nothing.
    """
    from . import swarm_review

    try:
        approved, source, operator, mode = _approved_consent(args, config, True)
        contract = consent.build_consent_contract(
            command="swarm-review",
            side_effects=swarm_review.REVIEW_SIDE_EFFECTS,
            dry_run=False,
            approved_scopes=approved,
            approval_source=source,
            mode=mode,
            operator=operator,
            target=f"{args.root} (the review verdicts of each cluster pull request)",
        )
    except ValueError as exc:
        return str(exc)
    return swarm_review.consent_refusal(contract)


def _swarm_review_argv(args: argparse.Namespace, pr: int, reviews: str, run_id: str) -> list[str]:
    """The ``keel review`` argv a cluster's verdicts are posted with — parsed by its own
    parser, so every default it has is the one the cluster gets."""
    argv = [
        "review",
        args.path,
        "--root",
        args.root,
        "--pr",
        str(pr),
        "--reviews",
        reviews,
        "--run-id",
        run_id,
        "--json",
    ]
    for approved in args.approve_scope:
        argv.extend(("--approve-scope", approved))
    if args.operator:
        argv.extend(("--operator", args.operator))
    if args.consent_mode:
        argv.extend(("--consent-mode", args.consent_mode))
    if args.reviewers is not None:
        argv.extend(("--reviewers", str(args.reviewers)))
    return argv


def _swarm_review_read_pull_request(
    args: argparse.Namespace, config: cfg.ProjectConfig
) -> Callable[[int, bool], Any]:
    """What ``swarm-review`` reads from a cluster pull request before any seat runs: its
    head, title and diff, and the tier and review contract ``keel review`` resolves for it
    — the same functions, with the argv ``keel review`` will be given."""
    from . import swarm_review

    def read(pr: int, with_diff: bool) -> swarm_review.PullRequestFacts:
        review_args = build_parser().parse_args(_swarm_review_argv(args, pr, "-", "-"))
        artifacts_ctx = _load_evidence_artifacts(_review_evidence_args(review_args, False), config)
        head = artifacts_ctx["head_sha"]
        if not isinstance(head, str) or not head:
            raise ValueError("the pull request names no head commit")
        tier, contract = _review_tier_and_contract(review_args, config, artifacts_ctx, None)
        diff = ""
        if with_diff:
            res = run_argv(["gh", "pr", "diff", str(pr)], cwd=args.root)
            if not res.ok:
                raise ValueError(
                    f"gh pr diff {pr} failed: {res.output.strip()[:200] or f'exit {res.code}'}"
                )
            diff = res.stdout or res.output
        title = artifacts_ctx.get("pr_title")
        return swarm_review.PullRequestFacts(
            head, title if isinstance(title, str) else "", tier, contract, diff
        )

    return read


def _swarm_review_read_head(args: argparse.Namespace, config: cfg.ProjectConfig):
    """The pull request's head right now, read again just before its verdicts are posted."""

    def read(pr: int) -> str:
        pull = _gh_json(["repos", _owner_repo(config), "pulls", str(pr)], cwd=args.root)
        head = pull.get("head") if isinstance(pull.get("head"), dict) else {}
        sha = head.get("sha")
        return sha if isinstance(sha, str) else ""

    return read


def _swarm_review_read_issue(args: argparse.Namespace) -> Callable[[int], tuple[str, str]]:
    def read(number: int) -> tuple[str, str]:
        facts, _reason = _read_swarm_issue(number, args.root)
        return (facts[0], facts[1]) if facts is not None else ("", "")

    return read


def _swarm_review_post(args: argparse.Namespace) -> Callable[[int, str, list, str], str]:
    """Post one cluster's approvals through ``keel review --live`` — the same function, with
    the head pinned (#1423): ``keel review`` refuses when the pull request's head is no
    longer the one the seats reviewed. ``""`` once posted, else ``keel review``'s reason."""
    import contextlib
    import io as stdio

    def post(pr: int, head_sha: str, items: list, run_id: str) -> str:
        out, err = stdio.StringIO(), stdio.StringIO()
        with tempfile.TemporaryDirectory(prefix="keel-swarm-review-") as tmp:
            bundle = Path(tmp) / "reviews.json"
            bundle.write_text(json.dumps(items), encoding="utf-8")
            review_args = build_parser().parse_args(
                [*_swarm_review_argv(args, pr, str(bundle), run_id), "--live"]
            )
            review_args.expected_head_sha = head_sha
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = _cmd_review(review_args)
        if code == 0:
            return ""
        lines = err.getvalue().strip().splitlines()
        return lines[-1] if lines else f"keel review exited {code}"

    return post


def _swarm_review_plan(
    args: argparse.Namespace, config: cfg.ProjectConfig, plan: swarm.SwarmPlan
) -> swarm.SwarmPlan:
    """The persisted plan, with each cluster's bench re-resolved when the operator passed
    ``--reviewers`` / ``--review-delegate`` — through the resolver ``swarm-plan`` used."""
    from . import swarm_review

    if args.reviewers is None and not args.review_delegate:
        return plan
    overrides = swarm.AssignmentOverrides(
        review_delegates=tuple(args.review_delegate), reviewers=args.reviewers
    )
    availability = providerprobe.jury_availability_for_any_tier(config, profile=None)

    def resolve(cluster: swarm.SwarmCluster) -> dict[str, Any] | None:
        if cluster.difficulty is None:
            return None
        return swarm.resolve_cluster_assignment(
            cluster,
            cluster.difficulty,
            config=config,
            overrides=overrides,
            jury_availability=availability,
        )

    return swarm_review.restaff_plan(plan, resolve)


def _cmd_swarm_review(args: argparse.Namespace) -> int:
    """``keel swarm-review`` (#1423): each cluster pull request reviewed by its own seats."""
    try:
        config = cfg.load_config(args.path)
    except FileNotFoundError:
        print(f"no such config: {args.path}", file=sys.stderr)
        return 1
    except cfg.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if args.live and (why := _swarm_review_consent(args, config)):
        print(f"swarm-review --live is refused: {why}", file=sys.stderr)
        return 1

    swarm_id = args.swarm_id or swarm.latest_swarm_id(args.root)
    try:
        plan = swarm.load_swarm_plan(swarm_id, root=args.root) if swarm_id else None
    except swarm.SwarmPlanError as exc:
        print(f"swarm-review: refusing the persisted plan: {exc}", file=sys.stderr)
        return 1
    if plan is None:
        print(
            "swarm-review reviews the pull requests of the plan swarm-run persisted, and "
            f"there is none for {swarm_id or 'any swarm run under this root'}; run "
            "swarm-run --live first, or name the run with --swarm-id",
            file=sys.stderr,
        )
        return 1

    from . import swarm_review, swarm_review_runtime

    result = swarm_review_runtime.review_wave_clusters(
        _swarm_review_plan(args, config, plan),
        args.wave,
        dry_run=not args.live,
        io=swarm_review_runtime.ReviewIO(
            find_pull_request=_swarm_land_find_pull_request(args, config),
            read_pull_request=_swarm_review_read_pull_request(args, config),
            read_head=_swarm_review_read_head(args, config),
            read_issue=_swarm_review_read_issue(args),
            post_verdicts=_swarm_review_post(args),
        ),
        root=args.root,
        config=config,
        registry=providers_mod.load_registry(),
        host_agent=agents.HOST_DEFAULT,
        seat_timeout=args.seat_timeout,
        max_workers=args.max_workers,
    )
    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
    else:
        print(swarm_review.render_swarm_review_result(result))
    return 0 if result.status == "success" else 1


def _cmd_canary(args: argparse.Namespace) -> int:
    try:
        cfg.load_config(args.path)
    except (cfg.ConfigError, OSError) as exc:
        print(f"keel canary: {exc}", file=sys.stderr)
        return 1

    from . import canary

    result = canary.run_canary_guard(
        args.path,
        pr_number=args.pr,
        commit_sha=args.commit,
        root=args.root,
        duration_m=args.duration,
        health_cmd=args.health_cmd,
        auto_revert=args.auto_revert,
    )

    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
    else:
        print(canary.render_canary_result(result))

    return 0 if result.passed else 1


def _cmd_rollback(args: argparse.Namespace) -> int:
    from . import canary

    result = canary.execute_rollback(
        args.commit,
        root=args.root,
    )

    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
    else:
        print(canary.render_rollback_result(result))

    return 0 if result.success else 1


def _cmd_cost_report(args: argparse.Namespace) -> int:
    from . import cost

    report = cost.generate_cost_report(root=args.root)

    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(cost.render_cost_report(report))

    return 0


def _cmd_stale_blockers(args: argparse.Namespace) -> int:
    from . import blockers

    report = blockers.stale_blockers(limit=args.limit, cwd=args.root)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(blockers.render(report))
    if not report["ok"]:
        return 1
    # 2: some blocker could not be read, so an empty or short list is not "all clear".
    return 2 if report["unknown_blockers"] else 0


def _finish_clock() -> float:
    return time.monotonic()


def _finish_sleep(seconds: float) -> None:
    time.sleep(seconds)


def _finish_invoke(argv: list[str], *, capture: bool) -> dict[str, object]:
    """Run one existing subcommand through :func:`main` — the same parser, the same
    handler, every refusal it already has. Under ``--json`` its output is captured so the
    finish document stays one JSON object; otherwise it prints as it would on its own."""
    if not capture:
        err = stdio.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                try:
                    code = main(argv)
                except SystemExit as exc:  # argparse refusing a flag must not escape as exit 2
                    code = exc.code if isinstance(exc.code, int) else 1
        finally:
            err_text = err.getvalue()
            if err_text:
                sys.stderr.write(err_text)
        if err_text.strip():
            return {"exit_code": code, "stderr": err_text.strip()}
        return {"exit_code": code}
    out, err = stdio.StringIO(), stdio.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = main([*argv, "--json"])
        except SystemExit as exc:  # argparse refusing a flag must not escape as exit 2
            code = exc.code if isinstance(exc.code, int) else 1
    text = out.getvalue()
    try:
        output: object = json.loads(text)
    except ValueError:
        output = text.strip()
    detail: dict[str, object] = {"exit_code": code, "output": output}
    if err.getvalue().strip():
        detail["stderr"] = err.getvalue().strip()
    return detail


def _finish_newest_verdict_at(
    args: argparse.Namespace, config: cfg.ProjectConfig
) -> datetime | None:
    """The newest verdict comment's ``created_at``, or ``None`` when it cannot be read.

    Unreadable verdicts are not stale: a real evidence failure must not be rerun
    because the comment list failed to load.
    """
    try:
        comments = _gh_json_list(
            ["repos", _owner_repo(config), "issues", str(args.pr), "comments"],
            cwd=args.root,
        )
    except ValueError:
        return None
    return finish.newest_verdict_at(comments)


def _finish_ci_summary(ci: object, base: str, pr: int) -> str:
    """One line for a CI snapshot, in the words ``keel merge`` uses for pending and failing."""
    state = ci.get("state") if isinstance(ci, dict) else None
    if state == "pass":
        return "all checks passing"
    if state == "no-checks":
        return "no checks reported"
    if isinstance(ci, dict) and (ci.get("failing_checks") or ci.get("pending_checks")):
        return _merge_state_reason("UNSTABLE", ci, base, pr)[1]
    return f"CI state is {state}"


def _finish_ci_result(
    status: str,
    reason: str,
    *,
    polls: int,
    elapsed: float,
    ci: object,
    reran: list[str],
) -> dict[str, object]:
    """The ``ci`` step's result: the same keys on every path, so a consumer can rely on them."""
    return {
        "status": status,
        "reason": reason,
        "polls": polls,
        "elapsed": round(elapsed, 1),
        "ci": ci,
        "reran": list(reran),
    }


def _finish_wait_ci(args: argparse.Namespace, config: cfg.ProjectConfig) -> dict[str, object]:
    """The bounded CI wait: poll the merge snapshot until it passes, fails or times out.

    Bounded twice — by ``--ci-timeout`` of elapsed time and by :func:`finish.poll_cap`
    polls — so no clock behaviour can make it spin. Running out of either is reported as
    ``timeout``; it is never a pass.
    """
    snap_args = argparse.Namespace(pr=args.pr, root=args.root, transport=args.transport)
    start = _finish_clock()
    reran: list[str] = []
    rerun_at: dict[str, float] = {}
    evidence_run_ids: list[str] = []
    verdict_at: datetime | None = None
    verdict_loaded = False
    unreadable = 0
    last_ci: object = None
    elapsed = 0.0
    cap = finish.poll_cap(args.ci_timeout, args.ci_interval)
    for poll in range(1, cap + 1):
        elapsed = _finish_clock() - start
        try:
            _, snapshot = _merge_snapshot_over_best_transport(snap_args)
        except _SnapshotFailed as exc:
            unreadable += 1
            exhausted = finish.read_failures_exhausted(unreadable)
            if exhausted or elapsed >= args.ci_timeout:
                return _finish_ci_result(
                    "fail" if exhausted else "timeout",
                    f"could not read CI state: {exc}",
                    polls=poll,
                    elapsed=elapsed,
                    ci=last_ci,
                    reran=reran,
                )
            _finish_sleep(finish.next_sleep(args.ci_interval, args.ci_timeout, elapsed))
            continue
        unreadable = 0
        last_ci = snapshot["ci"]
        settling = [n for n, at in rerun_at.items() if elapsed - at < args.ci_settle]
        # The published check stays red until the verify job finishes and PATCHes it.
        # While that re-requested job is still queued or running, required is waited
        # out past --ci-settle. The timeout and the poll cap still bound the wait.
        pending = finish._names(last_ci.get("pending_checks"))
        if evidence_run_ids and finish.EVIDENCE_VERIFY_CHECK in pending:
            settling.append(finish.EVIDENCE_REQUIRED_CHECK)
        rerun = list(args.rerun_flaky)
        failing = finish._names(last_ci.get("failing_checks"))
        # One evidence re-request per finish run, not one per check name. A check
        # that shows up on a later poll does not earn a second `gh run rerun`.
        if finish.EVIDENCE_CHECK_NAMES.intersection(failing) and not evidence_run_ids:
            if not verdict_loaded:
                verdict_loaded = True
                verdict_at = _finish_newest_verdict_at(args, config)
            rerun = [*rerun, *finish.stale_evidence_names(last_ci, verdict_at)]
        decision = finish.ci_decision(
            last_ci,
            elapsed=elapsed,
            timeout=args.ci_timeout,
            rerun=rerun,
            reran=reran,
            settling=settling,
            settle=args.ci_settle,
        )
        action = decision["action"]
        summary = _finish_ci_summary(last_ci, config.base_branch, args.pr)
        if not args.json:
            print(f"  ci poll {poll} ({elapsed:.0f}s): {summary}")

        ctx = {"polls": poll, "elapsed": elapsed, "ci": last_ci, "reran": reran}

        if action == finish.ACTION_PROCEED:
            if not getattr(args, "head_sha", None):
                repo = f"{config.owner}/{config.repo}" if config.owner and config.repo else None
                args.head_sha = snapshot.get("head_sha") or (
                    github.pr_head_ref_oid(args.pr, repo=repo, cwd=args.root)
                    if args.pr is not None
                    else git.rev_parse("HEAD", cwd=args.root)
                )
            if not getattr(args, "branch", None):
                args.branch = snapshot.get("branch") or git.current_branch(cwd=args.root)
            return _finish_ci_result("pass", "CI is green", **ctx)
        if action == finish.ACTION_FAILED:
            reason = summary
            evidence_still = finish.EVIDENCE_CHECK_NAMES.intersection(decision["names"])
            if evidence_run_ids and evidence_still:
                try:
                    repo = _owner_repo(config)
                except ValueError:
                    repo = None
                reason = finish.evidence_rerequest_reason(summary, evidence_run_ids, repo)
            return _finish_ci_result("fail", reason, **ctx)
        if action == finish.ACTION_TIMEOUT:
            return _finish_ci_result(
                "timeout", f"timed out after {args.ci_timeout}s waiting for CI: {summary}", **ctx
            )
        if action == finish.ACTION_RERUN:
            requested = [str(name) for name in decision["names"]]
            runs, why = github.failed_check_runs(args.pr, requested, cwd=args.root)
            if (
                why is not None
                and finish.EVIDENCE_VERIFY_CHECK in requested
                and finish.EVIDENCE_REQUIRED_CHECK in requested
            ):
                # The published check-run has no Actions link of its own. Ask again
                # without it — other checks in the request keep their own runs —
                # and attach required to the verify job, which republishes it.
                linked = [n for n in requested if n != finish.EVIDENCE_REQUIRED_CHECK]
                runs, why = github.failed_check_runs(args.pr, linked, cwd=args.root)
                if why is None:
                    runs[finish.EVIDENCE_REQUIRED_CHECK] = runs[finish.EVIDENCE_VERIFY_CHECK]
            if why is not None:
                return _finish_ci_result("fail", why, **ctx)
            # One rerun per Actions run: several failed checks can be jobs of one run, and
            # a second `gh run rerun` on a run already restarted is refused.
            by_run: dict[str, list[str]] = {}
            for name, run_id in runs.items():
                by_run.setdefault(run_id, []).append(name)
            for run_id, names in by_run.items():
                ok, why = github.rerun_run(run_id, cwd=args.root)
                if not ok:
                    return _finish_ci_result("fail", why, **ctx)
                reran.extend(names)
                if any(name in finish.EVIDENCE_CHECK_NAMES for name in names):
                    evidence_run_ids.append(run_id)
                rerun_at.update(dict.fromkeys(names, elapsed))
        _finish_sleep(finish.next_sleep(args.ci_interval, args.ci_timeout, elapsed))
    return _finish_ci_result(
        "timeout",
        f"timed out after {args.ci_timeout}s waiting for CI (poll limit reached)",
        polls=cap,
        elapsed=elapsed,
        ci=last_ci,
        reran=reran,
    )


def _finish_step(
    name: str, args: argparse.Namespace, config: cfg.ProjectConfig, consent_flags: list[str]
) -> dict[str, object]:
    """Run one planned step and return its result, ``status`` ``pass`` or the stop reason."""
    if name == finish.STEP_CI:
        return _finish_wait_ci(args, config)
    if name == finish.STEP_WINDOW:
        open_now = True
        if config.timezone and config.merge_window:
            open_now = window.is_merge_open(config.timezone, config.merge_window)
        return {
            "open": open_now,
            "status": "pass" if open_now else "window-closed",
            "reason": "" if open_now else "merge window is closed; not bypassed",
        }
    if name == finish.STEP_REVIEW:
        argv = finish.review_argv(
            path=args.path,
            root=args.root,
            pr=args.pr,
            issue=args.issue,
            reviews=args.reviews,
            closure=args.closure,
            consent=consent_flags,
        )
    elif name == finish.STEP_SHIP:
        head_sha = getattr(args, "head_sha", None)
        branch = getattr(args, "branch", None)
        argv = finish.ship_argv(
            path=args.path,
            root=args.root,
            pr=args.pr,
            issue=args.issue,
            branch=branch,
            head_sha=head_sha,
            run_id=args.run_id,
            capture_status=args.capture_status,
            capture_reason=args.capture_reason,
            capture_artifact=args.capture_artifact,
            implementer=args.implementer,
            consent=consent_flags,
        )
    else:
        argv = finish.merge_argv(
            path=args.path,
            root=args.root,
            pr=args.pr,
            issue=args.issue,
            method=args.method,
            transport=args.transport,
            run_id=args.run_id,
            consent=consent_flags,
        )
    result = _finish_invoke(argv, capture=args.json)
    passed = result["exit_code"] == 0
    result["status"] = "pass" if passed else "fail"
    result["reason"] = "" if passed else finish.step_refusal_reason(argv[0], result)
    if name == finish.STEP_SHIP and passed:
        try:
            records = ledger.read_records(
                ledger.resolve_path(args.root, config), warn=_ledger_warning
            )
        except ledger.LedgerError as exc:
            result["status"] = "fail"
            result["exit_code"] = 1
            result["reason"] = f"invalid run ledger: {exc}"
            return result
        matched, _ = ledger.gates_pass_for_head(records, args.pr, head_sha or "")
        if not matched:
            result["status"] = "fail"
            result["exit_code"] = 1
            result["reason"] = f"ship recorded no gates-pass for head {head_sha}"
    return result


def _cmd_finish(args: argparse.Namespace) -> int:
    if args.closure and args.reviews is None:
        print("--closure is posted by the review step; it needs --reviews", file=sys.stderr)
        return 1
    steps = finish.plan_steps(reviews=args.reviews is not None, rerun=args.rerun_flaky)
    try:
        config = cfg.load_config(args.path)
    except FileNotFoundError:
        print(f"no such config: {args.path}", file=sys.stderr)
        return 1
    except cfg.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    config = _effective_base_config(config, args.pr, args.root)
    results: list[dict[str, object]] = []
    doc: dict[str, object] = {
        "schema_version": finish.SCHEMA_VERSION,
        "pull_request": args.pr,
        "issue": args.issue,
        "status": "dry-run" if args.dry_run else "pass",
        "stopped_at": None,
        "reason": None,
        "steps": results,
    }
    consent_flags = finish.consent_argv(args.approve_scope, args.operator, args.consent_mode)
    for step in steps:
        name = str(step["name"])
        if args.dry_run:
            results.append(
                {
                    "name": name,
                    "step": name,
                    "status": "planned",
                    "description": step["description"],
                }
            )
            if not args.json:
                print(f"  {name:<7} {step['description']}")
            continue
        if not args.json:
            print(f"== keel finish: {name} ==")
        result = {"name": name, "step": name, **_finish_step(name, args, config, consent_flags)}
        results.append(result)
        if result["status"] != "pass":
            doc["status"] = result["status"]
            doc["stopped_at"] = name
            doc["reason"] = result["reason"]
            break
    if args.json:
        print(json.dumps(doc, indent=2, sort_keys=True))
    elif args.dry_run:
        print(f"keel finish — dry-run  PR #{args.pr}: {len(steps)} steps, nothing run")
    elif doc["status"] == "pass":
        print(f"keel finish — pass  PR #{args.pr} merged")
    else:
        print(f"keel finish — {doc['status']}  PR #{args.pr} stopped at {doc['stopped_at']}")
        print(f"  reason : {doc['reason']}")
    return 0 if doc["status"] in ("pass", "dry-run") else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="keel", description="keel — workflow core")
    parser.add_argument("--version", action="version", version=f"keel {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    p_version = sub.add_parser("version", help="print the keel version")
    p_version.set_defaults(func=_cmd_version)

    p_validate = sub.add_parser("validate", help="validate project config(s) against the schema")
    p_validate.add_argument("paths", nargs="+", help="path(s) to project.yaml")
    p_validate.add_argument(
        "--root", default=None, help="repo root; if set, also strict-validate extensions"
    )
    p_validate.set_defaults(func=_cmd_validate)

    p_plan = sub.add_parser("plan", help="render the backbone plan for a project")
    p_plan.add_argument("path", help="path to project.yaml")
    p_plan.add_argument("--root", default=".", help="repo root for resolving extensions")
    p_plan.add_argument(
        "--command",
        dest="command_contract",
        default="ship",
        help="adapter command contract to include in JSON output",
    )
    p_plan.add_argument(
        "--profile",
        choices=("standard", "compound"),
        default="standard",
        help="workflow profile for ship command contracts",
    )
    p_plan.add_argument(
        "--tdd",
        action="store_true",
        help=_TDD_FLAG_HELP,
    )
    p_plan.add_argument(
        "--loop",
        action="store_true",
        help=_LOOP_FLAG_HELP,
    )
    p_plan.add_argument(
        "--live",
        action="store_true",
        help="render a live preflight contract and fail if consent is missing",
    )
    p_plan.add_argument(
        "--approve-scope",
        action="append",
        default=[],
        help="approve a consent scope for this run; repeat or comma-separate",
    )
    p_plan.add_argument(
        "--operator",
        default=None,
        help="operator identifier to include in an approved consent record",
    )
    p_plan.add_argument(
        "--consent-mode",
        choices=consent.CONSENT_MODES,
        default=None,
        help="operator consent mode: explicit, standing, or agent",
    )
    p_plan.add_argument(
        "--target", default=None, help="task target to include in the consent prompt and record"
    )
    p_plan.add_argument(
        "--issue-title",
        default=None,
        help="issue title to include in the intake/readiness contract",
    )
    p_plan.add_argument(
        "--issue-body",
        default=None,
        help="issue body markdown to include in the intake/readiness contract",
    )
    p_plan.add_argument(
        "--issue-label",
        action="append",
        default=[],
        help="issue label for intake/readiness; repeat or comma-separate",
    )
    p_plan.add_argument(
        "--declared-file",
        action="append",
        default=[],
        metavar="PATH",
        help="expected repo-relative file for learning retrieval; repeat per file",
    )
    p_plan.add_argument(
        "--role",
        default=None,
        help="issue role label used to resolve knobs.team.implement.by_role",
    )
    p_plan.add_argument(
        "--delegate",
        default=None,
        help="per-run implementer override (provider or provider:model); "
        "wins over knobs.team.implement",
    )
    p_plan.add_argument(
        "--review-delegate",
        action="append",
        default=[],
        metavar="PROVIDER",
        help="per-run reviewer override, positional per slot: the first flag is slot A, "
        "the second slot B; repeatable",
    )
    _add_bench_args(p_plan)
    p_plan.add_argument(
        "--tier",
        dest="review_tier",
        type=int,
        choices=(1, 2, 3),
        default=None,
        help="risk tier to resolve the review contract and team assignment against",
    )
    p_plan.add_argument(
        "--review-comments",
        choices=("inline", "summary"),
        default="inline",
        help="review posting mode for ship-like command contracts",
    )
    p_plan.add_argument(
        "--reviewers",
        type=int,
        choices=(1, 2, 3),
        default=None,
        help="override the resolved reviewer count",
    )
    _add_jury_flags(
        p_plan,
        noun="the cross-vendor jury contract",
        advisory_help="run jury in advisory mode when enabled",
    )
    p_plan.add_argument(
        "--run-id",
        default=None,
        help="stamp the activity record for this run id (board visibility)",
    )
    p_plan.add_argument(
        "--issue",
        type=_positive_int,
        default=None,
        help="issue number to record on the activity stamp",
    )
    p_plan.add_argument(
        "--pull-request",
        type=_positive_int,
        default=None,
        help="pull request number to record on the activity stamp",
    )
    p_plan.add_argument("--json", action="store_true", help="emit structured JSON")
    p_plan.set_defaults(func=_cmd_plan)

    p_run = sub.add_parser("run-gates", help="run a project's command gates")
    p_run.add_argument("path", help="path to project.yaml")
    p_run.add_argument("--root", default=".", help="repo root for commands + extensions")
    p_run.add_argument(
        "--run-id",
        default=None,
        help="stamp the activity record for this run id (board visibility)",
    )
    p_run.add_argument(
        "--command",
        dest="gate_command",
        default="ship",
        help="command flow the gates belong to (for the activity stamp)",
    )
    p_run.add_argument(
        "--phase",
        dest="gate_phase",
        default="s8",
        help="flow phase to stamp when the gates run (default the test step)",
    )
    p_run.add_argument(
        "--issue",
        type=_positive_int,
        default=None,
        help="issue number to record on the activity stamp",
    )
    p_run.add_argument(
        "--pull-request",
        type=_positive_int,
        default=None,
        help="pull request number to record on the activity stamp",
    )
    p_run.add_argument(
        "--tdd",
        action="store_true",
        help="add the tdd-order gate to this run, as implement_mode: tdd would",
    )
    p_run.add_argument(
        "--phases",
        default=None,
        help="comma-separated backbone phases to execute (guard, test, pre-merge); a gate "
        "outside the scope is reported not_run, exactly as --defer-jury reports the jury. "
        "The s4 loop passes `--phases guard,test`, which is what it judges (#1172)",
    )
    p_run.add_argument(
        "--defer-jury",
        action="store_true",
        help="report the jury built-in not_run — deferred to the phase that convenes it — "
        "instead of dispatching a panel: the s4 loop's per-iteration gate run (#1165)",
    )
    p_run.add_argument(
        "--json",
        action="store_true",
        help="emit the machine report — the plan beside the outcomes — that keel loop "
        "brief --gates reads; the exit code is unchanged",
    )
    p_run.set_defaults(func=_cmd_run_gates)

    p_window = sub.add_parser("window", help="is the merge window open now?")
    p_window.add_argument("path", help="path to project.yaml")
    p_window.set_defaults(func=_cmd_window)

    p_claim = sub.add_parser("claim", help="claim a single-host keel resource")
    p_claim.add_argument("--root", default=".", help="repo root for the claim store")
    p_claim.add_argument("--owner", required=True, help="claim owner id")
    p_claim.add_argument("--json", action="store_true", help="emit structured JSON")
    p_claim.add_argument("resource", help="resource name, e.g. merge")
    p_claim.set_defaults(func=_cmd_claim)

    p_release = sub.add_parser("release", help="release a single-host keel resource")
    p_release.add_argument("--root", default=".", help="repo root for the claim store")
    p_release.add_argument("--owner", default=None, help="claim owner id; omit to release any")
    p_release.add_argument("--json", action="store_true", help="emit structured JSON")
    p_release.add_argument("resource", help="resource name, e.g. merge")
    p_release.set_defaults(func=_cmd_release)

    p_guard = sub.add_parser(
        "guard", help="evaluate an issue against the deterministic blocker ruleset"
    )
    p_guard.add_argument("path", help="path to project.yaml")
    p_guard.add_argument("--root", default=".", help="repo root for live gh issue fetch")
    p_guard.add_argument(
        "--issue",
        type=_positive_int,
        default=None,
        help="issue number to fetch title/labels live (offline: use the flags)",
    )
    p_guard.add_argument("--issue-title", default=None, help="issue title for offline evaluation")
    p_guard.add_argument(
        "--issue-labels", default=None, help="comma-separated issue labels for offline evaluation"
    )
    p_guard.add_argument("--json", action="store_true", help="emit structured JSON")
    p_guard.set_defaults(func=_cmd_guard)

    p_finish = sub.add_parser(
        "finish",
        help="finish an open PR: post reviews, wait for CI (bounded), ship, merge",
    )
    p_finish.add_argument("path", help="path to project.yaml")
    p_finish.add_argument("--root", default=".", help="repo root for git/GitHub operations")
    p_finish.add_argument("--pr", type=_positive_int, required=True, help="pull request number")
    p_finish.add_argument(
        "--issue", type=_positive_int, required=True, help="issue the pull request closes"
    )
    p_finish.add_argument(
        "--reviews",
        default=None,
        help="JSON array of reviewer verdicts; posted first through keel review --live",
    )
    p_finish.add_argument(
        "--closure", default=None, help="ship_run-shaped JSON record keel review posts as closure"
    )
    p_finish.add_argument(
        "--ci-timeout",
        type=_positive_int,
        default=1800,
        help="seconds to wait for CI before reporting a timeout (default: 1800)",
    )
    p_finish.add_argument(
        "--ci-interval",
        type=_positive_int,
        default=30,
        help="seconds between CI polls (default: 30)",
    )
    p_finish.add_argument(
        "--ci-settle",
        type=_bounded_int(0),
        default=120,
        help=(
            "seconds an empty check set, and a failure just rerun, are waited on before "
            "they are believed (default: 120)"
        ),
    )
    p_finish.add_argument(
        "--rerun-flaky",
        action="append",
        default=[],
        metavar="NAME",
        help="rerun the failed check with exactly this name once; repeatable",
    )
    p_finish.add_argument(
        "--method",
        choices=("squash", "merge", "rebase"),
        default="squash",
        help="GitHub merge method",
    )
    p_finish.add_argument(
        "--transport",
        choices=_TRANSPORT_CHOICES,
        default="auto",
        help="how to reach GitHub: auto probes GraphQL once, rest forces the REST API",
    )
    p_finish.add_argument("--run-id", default=None, help="run id for the ledger and the merge")
    p_finish.add_argument("--head-sha", default=None, help="head commit SHA passed to keel ship")
    p_finish.add_argument("--branch", default=None, help="branch name passed to keel ship")
    p_finish.add_argument(
        "--capture-status",
        type=_capture_status_arg,
        default=CAPTURE_STATUS_NOT_RUN,
        help=(
            "capture outcome passed to keel ship (required there for a live ledger append); "
            f"default '{CAPTURE_STATUS_NOT_RUN}', because finish runs before capture"
        ),
    )
    p_finish.add_argument("--capture-reason", default=None, help="passed to keel ship")
    p_finish.add_argument("--capture-artifact", default=None, help="passed to keel ship")
    p_finish.add_argument("--implementer", default=None, help="passed to keel ship")
    p_finish.add_argument(
        "--approve-scope",
        action="append",
        default=[],
        help="approve a consent scope for every step; repeat or comma-separate",
    )
    p_finish.add_argument("--operator", default=None, help="operator identifier for consent")
    p_finish.add_argument(
        "--consent-mode", choices=consent.CONSENT_MODES, default=None, help="operator consent mode"
    )
    p_finish.add_argument(
        "--dry-run", action="store_true", help="print the plan of steps; run nothing"
    )
    p_finish.add_argument("--json", action="store_true", help="emit structured JSON")
    p_finish.set_defaults(func=_cmd_finish)

    p_merge = sub.add_parser("merge", help="perform the fail-closed core-owned PR merge")
    p_merge.add_argument("path", help="path to project.yaml")
    p_merge.add_argument("--root", default=".", help="repo root for git/GitHub operations")
    p_merge.add_argument("--pr", type=_positive_int, required=True, help="pull request number")
    p_merge.add_argument(
        "--issue",
        type=_positive_int,
        default=None,
        help="linked issue number for evidence verification",
    )
    p_merge.add_argument(
        "--method",
        choices=("squash", "merge", "rebase"),
        default="squash",
        help="GitHub merge method",
    )
    p_merge.add_argument("--owner", default=None, help="resource claim owner id")
    p_merge.add_argument(
        "--hotfix",
        action="store_true",
        help=(
            "emergency merge with a recorded justification: bypasses the merge window "
            "and the gates-pass check for the head (CI, evidence and the head pin still apply)"
        ),
    )
    p_merge.add_argument(
        "--blocker-rule", default=None, help="keel guard rule id justifying a --hotfix bypass"
    )
    p_merge.add_argument(
        "--operator-override",
        action="store_true",
        help="authorize a --hotfix bypass as a named operator (audited)",
    )
    p_merge.add_argument(
        "--run-id",
        default=None,
        help="run id for the checkpoint gate (defaults to the gates-pass run id)",
    )
    p_merge.add_argument(
        "--no-checkpoint-gate",
        action="store_true",
        help="bypass the checkpoint gate as a named operator (audited)",
    )
    p_merge.add_argument(
        "--issue-title", default=None, help="issue title for offline blocker-rule validation"
    )
    p_merge.add_argument(
        "--issue-labels",
        default=None,
        help="comma-separated issue labels for offline blocker-rule validation",
    )
    p_merge.add_argument("--dry-run", action="store_true", help="verify only; do not merge")
    p_merge.add_argument(
        "--transport",
        choices=_TRANSPORT_CHOICES,
        default="auto",
        help="how to reach GitHub: auto probes GraphQL once, rest forces the REST API",
    )
    p_merge.add_argument(
        "--approve-scope",
        action="append",
        default=[],
        help="approve a consent scope for this merge",
    )
    p_merge.add_argument(
        "--operator", default=None, help="operator identifier for consent evidence"
    )
    p_merge.add_argument(
        "--consent-mode", choices=consent.CONSENT_MODES, default=None, help="operator consent mode"
    )
    p_merge.add_argument(
        "--risk-tier",
        choices=consent.RISK_TIERS,
        default="tier-1",
        help="risk tier for deterministic escalation evaluation",
    )
    p_merge.add_argument(
        "--trust-signal",
        choices=consent.TRUST_SIGNALS,
        default="medium",
        help="trust signal for deterministic escalation evaluation",
    )
    p_merge.add_argument(
        "--retry-count",
        type=int,
        default=0,
        help="retry count for deterministic escalation evaluation",
    )
    p_merge.add_argument(
        "--conflicting-sources",
        action="store_true",
        help="mark conflicting sources for escalation evaluation",
    )
    p_merge.add_argument(
        "--changed-lines", type=int, default=0, help="changed-line count for escalation evaluation"
    )
    p_merge.add_argument(
        "--escalation-side-effect",
        action="append",
        default=[],
        help="additional side-effect signal for escalation evaluation",
    )
    p_merge.add_argument(
        "--review-comments",
        choices=("inline", "summary"),
        default="inline",
        help="review posting mode for evidence verification",
    )
    p_merge.add_argument(
        "--reviewers",
        type=int,
        choices=(1, 2, 3),
        default=None,
        help="override required reviewer count",
    )
    _add_jury_flags(
        p_merge,
        noun="jury evidence",
        advisory_help="make jury advisory for evidence verification",
    )
    p_merge.add_argument("--gate-label", default=None, help="override evidence gate label")
    _add_bench_args(p_merge)
    p_merge.add_argument("--json", action="store_true", help="emit structured JSON")
    p_merge.set_defaults(func=_cmd_merge)

    p_wr = sub.add_parser("worktree-remove", help="safely remove a registered nested worktree")
    p_wr.add_argument("--root", default=".", help="repo root")
    p_wr.add_argument("--json", action="store_true", help="emit structured JSON")
    p_wr.add_argument("worktree", help="worktree path to remove")
    p_wr.set_defaults(func=_cmd_worktree_remove)

    p_ledger = sub.add_parser("ledger", help="read the structured run ledger offline")
    p_ledger.add_argument("path", help="path to project.yaml")
    p_ledger.add_argument("--root", default=".", help="repo root for resolving the ledger path")
    p_ledger.add_argument(
        "--limit", type=_positive_int, default=None, help="return only the newest N records"
    )
    p_ledger.add_argument("--json", action="store_true", help="emit structured JSON")
    p_ledger.set_defaults(func=_cmd_ledger)

    p_capture = sub.add_parser(
        "capture-verify",
        help="verify post-merge capture markers for merged PRs",
    )
    p_capture.add_argument("path", help="path to project.yaml")
    p_capture.add_argument("--root", default=".", help="repo root for resolving the ledger path")
    p_capture.add_argument(
        "--merged-pr",
        type=_positive_int,
        action="append",
        help="merged PR number expected to have a capture marker "
        "(explicit override; always added to the derived set)",
    )
    p_capture.add_argument(
        "--from-transport",
        action="store_true",
        help="derive the merged-PR set from the transport instead of "
        "trusting --merged-pr (also runs reconcile cross-checks)",
    )
    p_capture.add_argument(
        "--merged-since",
        default=None,
        help="with --from-transport, only PRs merged on/after this date (YYYY-MM-DD)",
    )
    p_capture.add_argument(
        "--merged-prs-json",
        default=None,
        help='offline transport fixture: JSON array of {"number": N}',
    )
    p_capture.add_argument(
        "--pr-reviews-json",
        default=None,
        help="offline fixture path; presence activates reconcile checks",
    )
    p_capture.add_argument(
        "--verdict-count",
        type=_verdict_count_arg,
        action="append",
        default=None,
        metavar="PR=N",
        help="evidence-side review-verdict count for a PR (offline fixture)",
    )
    p_capture.add_argument("--json", action="store_true", help="emit structured JSON")
    p_capture.set_defaults(func=_cmd_capture_verify)

    p_land = sub.add_parser(
        "capture-land",
        help="land this run's learning document on a branch — the pull request's own with "
        "--onto, else the base branch (no checkout, no merge)",
    )
    p_land.add_argument("path", help="path to project.yaml")
    p_land.add_argument("--root", default=".", help="repo root the sink path resolves against")
    p_land.add_argument(
        "--pr",
        type=_positive_int,
        default=None,
        help="pull request the lesson came from; also how the artifact is read from the ledger",
    )
    p_land.add_argument(
        "--issue",
        type=_positive_int,
        default=None,
        help="issue the lesson came from; recorded in the commit's marker line",
    )
    p_land.add_argument(
        "--artifact",
        default=None,
        help="repo-relative path to land (default: capture.artifact of the PR's ship_run record)",
    )
    p_land.add_argument("--remote", default="origin", help="remote holding the base branch")
    p_land.add_argument(
        "--onto",
        default=None,
        help="land on this branch instead of the base branch — the pull request's own, so "
        "the lesson merges with the work it describes",
    )
    p_land.add_argument(
        "--write",
        action="store_true",
        help="write the lesson first — from the pull request, its issue and the gates-pass "
        "recorded for its head — then land it; a lesson already on the pull request is reused",
    )
    p_land.add_argument(
        "--attempts",
        type=_positive_int,
        default=capture.LEARNING_LAND_ATTEMPTS,
        help="rebuild-and-retry budget when a concurrent ship pushes first",
    )
    p_land.add_argument(
        "--dry-run", action="store_true", help="report what would be landed, push nothing"
    )
    p_land.add_argument("--json", action="store_true", help="emit structured JSON")
    p_land.set_defaults(func=_cmd_capture_land)

    p_consent = sub.add_parser(
        "consent-verify",
        help="reconcile observed PR side effects against approved consent scopes",
    )
    p_consent.add_argument("path", help="path to project.yaml")
    p_consent.add_argument(
        "--root", default=".", help="repo root for live gh observation and the ledger path"
    )
    p_consent.add_argument(
        "--pr", type=_positive_int, required=True, help="pull request number to reconcile"
    )
    p_consent.add_argument(
        "--ledger-jsonl",
        default=None,
        help="offline run-ledger JSONL fixture; otherwise the configured "
        "ledger under --root is read for the consent record",
    )
    p_consent.add_argument(
        "--offline",
        action="store_true",
        help="use only the supplied observed-effect flags; make no gh calls",
    )
    p_consent.add_argument(
        "--pr-exists",
        action="store_true",
        help="offline: the PR exists (implies git push + gh pr create)",
    )
    p_consent.add_argument(
        "--commented", action="store_true", help="offline: comments were posted on the PR"
    )
    p_consent.add_argument("--merged", action="store_true", help="offline: the PR was merged")
    p_consent.add_argument(
        "--labeled", action="store_true", help="offline: labels were written on the PR"
    )
    p_consent.add_argument(
        "--head-sha",
        default=None,
        help="offline: the PR's current head commit; a swarm cluster's delegated consent "
        "applies only while it is the commit the worker pushed",
    )
    p_consent.add_argument("--json", action="store_true", help="emit structured JSON")
    p_consent.set_defaults(func=_cmd_consent_verify)

    p_close = sub.add_parser(
        "close-reconcile",
        help="flag issues closed or status-done without a merge-attesting ledger record",
    )
    p_close.add_argument("path", help="path to project.yaml")
    p_close.add_argument(
        "--root", default=".", help="repo root for live gh observation and the ledger path"
    )
    p_close.add_argument(
        "--issue",
        type=_positive_int,
        action="append",
        required=True,
        help="issue number to reconcile (repeat for several)",
    )
    p_close.add_argument(
        "--ledger-jsonl",
        default=None,
        help="offline run-ledger JSONL fixture; otherwise the configured "
        "ledger under --root is read for the ship_run records",
    )
    p_close.add_argument(
        "--offline",
        action="store_true",
        help="use only the supplied lifecycle flags; make no gh calls "
        "(test/back-compat; live mode reads host-authoritative state)",
    )
    p_close.add_argument(
        "--closed",
        action="store_true",
        help="offline only: treat every --issue as closed (ignored when live)",
    )
    p_close.add_argument(
        "--status-done",
        action="store_true",
        help="offline only: treat every --issue as carrying the done label (ignored when live)",
    )
    p_close.add_argument("--json", action="store_true", help="emit structured JSON")
    p_close.set_defaults(func=_cmd_close_reconcile)

    p_dryrun = sub.add_parser(
        "dryrun-verify",
        help="assert a dry run left no new ledger record, branch, or PR (post-hoc)",
    )
    p_dryrun.add_argument("path", help="path to project.yaml")
    p_dryrun.add_argument(
        "--root", default=".", help="repo root for the ledger, git, and gh observation"
    )
    p_dryrun.add_argument(
        "--run-id", required=True, help="the rehearsed dry-run id whose leaks to detect"
    )
    p_dryrun.add_argument(
        "--issue",
        type=_positive_int,
        required=True,
        help="the issue the dry run rehearsed (scopes branch/PR attribution)",
    )
    p_dryrun.add_argument(
        "--before-json",
        required=True,
        help="JSON snapshot {ledger_run_ids, branches, pr_numbers} captured before the dry run",
    )
    p_dryrun.add_argument(
        "--after-json",
        default=None,
        help="offline after-snapshot JSON; otherwise gathered live from the ledger, git, and gh",
    )
    p_dryrun.add_argument("--json", action="store_true", help="emit structured JSON")
    p_dryrun.set_defaults(func=_cmd_dryrun_verify)

    p_reconcile = sub.add_parser(
        "capture-reconcile",
        help="plan idempotent post-merge capture reconciliation actions",
    )
    p_reconcile.add_argument("path", help="path to project.yaml")
    p_reconcile.add_argument("--root", default=".", help="repo root for resolving the ledger path")
    p_reconcile.add_argument(
        "--merged-pr",
        type=_positive_int,
        action="append",
        required=True,
        help="merged PR number to reconcile",
    )
    p_reconcile.add_argument(
        "--linked-issue",
        type=_parse_pr_issue_mapping,
        action="append",
        default=[],
        help="unambiguous PR-to-issue mapping as PR=ISSUE; repeat for multiple issues",
    )
    p_reconcile.add_argument(
        "--capture-capability",
        choices=("available", "unavailable"),
        default="unavailable",
        help="whether the capture extension capability is currently available",
    )
    p_reconcile.add_argument(
        "--live", action="store_true", help="label the output as a live reconciliation plan"
    )
    p_reconcile.add_argument("--json", action="store_true", help="emit structured JSON")
    p_reconcile.set_defaults(func=_cmd_capture_reconcile)

    p_step = sub.add_parser(
        "step-verify",
        help="verify a persisted step handoff against the evidence report",
    )
    p_step.add_argument("--step", required=True, help="backbone step id, e.g. s7")
    p_step.add_argument(
        "--project",
        default=None,
        help="path to project.yaml, so the required evidence is derived from the same "
        "knobs.team the ship run resolved; without it the tier-derived bench is used",
    )
    p_step.add_argument(
        "--tier",
        dest="review_tier",
        type=int,
        choices=(1, 2, 3),
        default=None,
        help="risk tier the review contract is resolved against (needs --project)",
    )
    p_step.add_argument("--handoff-file", required=True, help="JSON step handoff file")
    p_step.add_argument(
        "--evidence-report",
        required=True,
        help="JSON evidence verification report or verification block",
    )
    p_step.add_argument(
        "--review-comments",
        choices=("inline", "summary"),
        default="inline",
        help="review posting mode in the ship contract",
    )
    p_step.add_argument(
        "--reviewers",
        type=int,
        choices=(1, 2, 3),
        default=None,
        help="override the required reviewer verdict count",
    )
    _add_jury_flags(
        p_step,
        noun="the cross-vendor jury requirement",
        advisory_help="make an enabled jury advisory instead of required",
    )
    p_step.add_argument(
        "--dry-run", action="store_true", help="verify with dry-run evidence requirements"
    )
    p_step.add_argument(
        "--not-enforced", action="store_true", help="verify with evidence requirements disabled"
    )
    _add_bench_args(p_step)
    p_step.add_argument("--json", action="store_true", help="emit structured JSON")
    p_step.set_defaults(func=_cmd_step_verify)

    p_rc = sub.add_parser(
        "runcontrols",
        help="append/evaluate deterministic run-control events",
    )
    p_rc.add_argument("events_file", help="JSON array run-events file")
    p_rc.add_argument("--event-json", default=None, help="single event JSON object to append")
    p_rc.add_argument("--step", default=None, help="event step id")
    p_rc.add_argument("--slot", default=None, help="event slot name")
    p_rc.add_argument("--action", default=None, help="event action")
    p_rc.add_argument("--output-fingerprint", default=None, help="event output fingerprint")
    p_rc.add_argument("--diff-fingerprint", default=None, help="event diff fingerprint")
    p_rc.add_argument("--work-units", type=int, default=None, help="event work-unit count")
    p_rc.add_argument("--soft-failure", action="store_true", help="mark event as soft failure")
    p_rc.add_argument(
        "--provider", default=None, help="provider that ran the event (s4 implement, s9 fix)"
    )
    p_rc.add_argument(
        "--attribution",
        default=None,
        help="attribution label for that provider, as keel delegate run computed it",
    )
    p_rc.add_argument("--stage", default=None, help="fix-ladder stage: implementer, gate or host")
    p_rc.add_argument("--round", type=int, default=None, help="fix round this event records")
    p_rc.add_argument(
        "--max-work-units",
        type=int,
        default=runcontrols.DEFAULT_RUN_BUDGET,
        help="run budget hard cap",
    )
    p_rc.add_argument(
        "--default-step-cap",
        type=int,
        default=runcontrols.DEFAULT_STEP_CAP,
        help="default per-step/slot iteration cap",
    )
    p_rc.add_argument(
        "--step-cap",
        action="append",
        default=[],
        help="override per-slot cap as SLOT=N; repeatable",
    )
    p_rc.add_argument(
        "--identical-action-threshold",
        type=int,
        default=runcontrols.DEFAULT_IDENTICAL_THRESHOLD,
        help="oscillation threshold for repeated identical actions",
    )
    p_rc.add_argument(
        "--alternating-diff-window",
        type=int,
        default=runcontrols.DEFAULT_ALTERNATION_WINDOW,
        help="oscillation window for alternating diff fingerprints",
    )
    p_rc.add_argument("--dry-run", action="store_true", help="evaluate without appending the event")
    p_rc.add_argument("--json", action="store_true", help="emit structured JSON")
    p_rc.set_defaults(func=_cmd_runcontrols)

    p_fix = sub.add_parser(
        "fixloop",
        help="route review findings back to a fixer (s9)",
    )
    p_fix_sub = p_fix.add_subparsers(dest="fixloop_command", metavar="<subcommand>")
    p_fb = p_fix_sub.add_parser("brief", help="render one round's fix brief and name its fixer")
    p_fb.add_argument("--pr", type=int, default=None, help="pull request the findings are on")
    p_fb.add_argument("--findings", required=True, help="JSON findings file (array or envelope)")
    p_fb.add_argument("--round", type=int, default=1, help="fix round (1-based)")
    p_fb.add_argument(
        "--budget",
        type=int,
        default=fixloop.DEFAULT_ROUND_BUDGET,
        help=f"review-fix round budget (default {fixloop.DEFAULT_ROUND_BUDGET})",
    )
    p_fb.add_argument(
        "--unavailable",
        action="append",
        default=[],
        help="provider that cannot take this round; repeatable, skipped on the ladder",
    )
    p_fb.add_argument("--issue", type=int, default=None, help="issue the change closes")
    p_fb.add_argument("--head", default=None, help="current PR head SHA")
    p_fb.add_argument("--fix-sha", default=None, help="fix commit SHA, once it exists")
    p_fb.add_argument("--tier", type=int, default=None, help="risk tier resolved at s5")
    p_fb.add_argument("--role", default=None, help="issue role label selecting the team seat")
    p_fb.add_argument("--delegate", default=None, help="implementer override, as ship's")
    p_fb.add_argument("--host-agent", default=None, help="host agent driving this run")
    p_fb.add_argument("--out", default=None, help="write the brief here (a delegate prompt file)")
    p_fb.add_argument("--cwd", default=None, help="worktree the fix runs in, for the dispatch")
    p_fb.add_argument("--timeout", type=int, default=None, help="dispatch timeout in seconds")
    p_fb.add_argument("--root", default=".", help="project root")
    p_fb.add_argument(
        "--project", dest="path", default=None, help="project.yaml holding knobs.team"
    )
    p_fb.add_argument(
        "--no-project",
        action="store_true",
        help="deliberately resolve without a team policy: no knobs.team, so the host "
        "agent fixes. Without it an unreadable config is a refusal, not a default",
    )
    p_fb.add_argument("--json", action="store_true", help="emit the structured document")
    p_fb.set_defaults(func=_cmd_fixloop_brief)

    p_loop = sub.add_parser(
        "loop",
        help="the bounded, gate-verified s4 iteration loop (#1165)",
    )
    p_loop_sub = p_loop.add_subparsers(dest="loop_command", metavar="<subcommand>")
    p_lb = p_loop_sub.add_parser(
        "brief", help="decide one iteration's outcome and render the next iteration's brief"
    )
    p_lb.add_argument(
        "--iteration", type=_positive_int, required=True, help="the iteration that just ran"
    )
    p_lb.add_argument("--brief", required=True, help="the base implement brief (a file)")
    p_lb.add_argument(
        "--gates",
        required=True,
        help="that iteration's gate outcomes: a keel run-gates --json report, a keel ship "
        "--json document, a {gate_outcomes: [...]} envelope, or a bare list",
    )
    p_lb.add_argument(
        "--title", default=None, help="issue title, for the iteration's commit subject"
    )
    p_lb.add_argument(
        "--out", default=None, help="write the next brief here (a delegate prompt file)"
    )
    p_lb.add_argument(
        "--loop",
        action="store_true",
        help="the run was started with --loop: switch the loop on for a project whose "
        "knobs.loop is absent or disabled, against its numbers",
    )
    p_lb.add_argument(
        "--max-iterations",
        type=_bounded_int(loop.MIN_ITERATIONS, loop.MAX_ITERATIONS_LIMIT),
        default=None,
        help="explicit budget for this run (1..10); without it knobs.loop is the policy",
    )
    p_lb.add_argument(
        "--gate-output-max-bytes",
        type=_bounded_int(loop.MIN_GATE_OUTPUT_BYTES),
        default=None,
        help="cap on each gate's quoted output (at least 256); defaults to "
        "knobs.loop.gate_output_max_bytes",
    )
    p_lb.add_argument("--tdd", action="store_true", help="the run is in implement_mode: tdd")
    p_lb.add_argument("--root", default=".", help="project root")
    p_lb.add_argument(
        "--project", dest="path", default=None, help="project.yaml holding knobs.loop"
    )
    p_lb.add_argument("--json", action="store_true", help="emit the structured document")
    p_lb.set_defaults(func=_cmd_loop_brief)

    p_attr = sub.add_parser(
        "attribution",
        help="print keel's attribution labels for a delegate vendor/model",
    )
    p_attr.add_argument("--vendor", required=True, help="delegate vendor, e.g. agy or codex")
    p_attr.add_argument("--model", default=None, help="effective model id, when known")
    p_attr.add_argument(
        "--profile",
        default=None,
        help="knobs.delegate_profiles entry that ran (requires --config)",
    )
    p_attr.add_argument(
        "--config",
        default=None,
        help="path to project.yaml; enables vendor/profile validation",
    )
    p_attr.add_argument("--json", action="store_true", help="emit the attribution record as JSON")
    p_attr.set_defaults(func=_cmd_attribution)

    p_jd = sub.add_parser(
        "jury-diff",
        help="write the diff the jury reads, with the PR's base facts ahead of it",
    )
    p_jd.add_argument("path", help="path to project.yaml")
    p_jd.add_argument("--root", default=".", help="repo root for GitHub operations")
    p_jd.add_argument("--diff", required=True, help="the diff file the panel would read")
    p_jd.add_argument("--out", required=True, help="where to write the jury's input")
    jd_source = p_jd.add_mutually_exclusive_group()
    jd_source.add_argument("--pr", type=_positive_int, default=None, help="read the PR body")
    jd_source.add_argument(
        "--pr-body-file", default=None, help="read the PR body from a file (offline)"
    )
    p_jd.set_defaults(func=_cmd_jury_diff)

    p_post = sub.add_parser(
        "post-comment",
        help="post or update a deterministic GitHub issue/PR artifact comment",
    )
    p_post.add_argument("path", help="path to project.yaml")
    p_post.add_argument("--root", default=".", help="repo root for GitHub operations")
    p_post.add_argument("--target", required=True, help="comment target as issue:N or pr:N")
    p_post.add_argument(
        "--artifact",
        required=True,
        choices=(
            "closure-comment",
            "issue-update",
            "review-verdict",
            "jury-verdict",
            "review-cycle-summary",
            "extension-result",
            "step-handoff",
            "run-control-halt",
            "ship-provenance",
        ),
        help="artifact contract expected in --body-file",
    )
    p_post.add_argument("--body-file", required=True, help="rendered markdown body to post")
    p_post.add_argument(
        "--run-id",
        default=None,
        help="update the existing same-marker comment for this run id when present",
    )
    p_post.add_argument("--dry-run", action="store_true", help="plan only; do not mutate GitHub")
    p_post.add_argument("--json", action="store_true", help="emit structured JSON")
    p_post.set_defaults(func=_cmd_post_comment)

    p_review = sub.add_parser(
        "review",
        help="orchestrate a supplied review evidence bundle: render, post, re-verify",
    )
    p_review.add_argument("path", help="path to project.yaml")
    p_review.add_argument("--root", default=".", help="repo root for GitHub operations")
    p_review.add_argument(
        "--pr", type=_positive_int, required=True, help="pull request number to attach verdicts to"
    )
    p_review.add_argument(
        "--reviews",
        default=None,
        help="JSON array of reviewer verdict objects supplied by the host",
    )
    p_review.add_argument(
        "--from-jury",
        default=None,
        help=(
            "ai-jury JSON report whose per-reviewer ballots are the review: posts one "
            "head-pinned verdict per panelist with vendor provenance, plus the jury verdict"
        ),
    )
    p_review.add_argument(
        "--issue",
        type=_positive_int,
        default=None,
        help="linked issue number; otherwise inferred from PR body",
    )
    p_review.add_argument(
        "--closure",
        default=None,
        help="optional ship_run-shaped JSON record to post as the closure",
    )
    p_review.add_argument(
        "--reviewers",
        type=int,
        choices=(1, 2, 3),
        default=None,
        help="override the required reviewer verdict count",
    )
    _add_jury_flags(
        p_review,
        noun="the cross-vendor jury requirement",
        advisory_help="make an enabled jury advisory instead of required",
    )
    p_review.add_argument(
        "--head-sha", default=None, help="offline PR head SHA used to pin verdict evidence"
    )
    p_review.add_argument(
        "--changed-file",
        action="append",
        default=[],
        help="offline changed file path; repeat to derive tier from fixtures",
    )
    p_review.add_argument(
        "--run-id", default="run", help="run id; per-reviewer sub-keys bind idempotent comments"
    )
    p_review.add_argument(
        "--verify",
        action="store_true",
        help="run evidence-verify after posting and include the outcome",
    )
    p_review.add_argument(
        "--dry-run",
        action="store_true",
        help="render and print what would post; do not mutate GitHub",
    )
    p_review.add_argument(
        "--live", action="store_true", help="actually post the rendered bundle (consent-gated)"
    )
    p_review.add_argument(
        "--approve-scope",
        action="append",
        default=[],
        help="approve a consent scope for the live run; repeatable",
    )
    p_review.add_argument(
        "--operator", default=None, help="operator identity recorded with an approved live run"
    )
    p_review.add_argument(
        "--consent-mode",
        choices=consent.CONSENT_MODES,
        default=None,
        help="override the project consent mode for this run",
    )
    _add_bench_args(p_review)
    p_review.add_argument("--json", action="store_true", help="emit structured JSON")
    p_review.set_defaults(func=_cmd_review)

    p_rcs = sub.add_parser(
        "review-cycle-summary",
        help="render the deterministic multi-reviewer review-cycle summary comment",
    )
    p_rcs.add_argument(
        "--findings",
        required=True,
        help="JSON array of reviewer findings blocks supplied by the host",
    )
    p_rcs.add_argument("--head-sha", default=None, help="PR head SHA to pin the summary to")
    p_rcs.add_argument(
        "--run-id",
        default=None,
        help="embed a run-id marker so an idempotent re-post edits in place",
    )
    p_rcs.add_argument("--json", action="store_true", help="emit structured JSON")
    p_rcs.set_defaults(func=_cmd_review_cycle_summary)

    p_report = sub.add_parser(
        "render-report",
        help="render a deterministic reporting comment (coverage / deps-audit / flake-audit)",
    )
    p_report.add_argument(
        "--kind",
        required=True,
        choices=("coverage", "deps-audit", "flake-audit", "scan-finding", "triage-audit"),
        help="which reporting artifact to render",
    )
    p_report.add_argument(
        "--payload", required=True, help="JSON object of renderer fields supplied by the host"
    )
    p_report.add_argument("--json", action="store_true", help="emit structured JSON")
    p_report.set_defaults(func=_cmd_render_report)

    p_evidence = sub.add_parser(
        "evidence-verify",
        help="verify required pre-merge ship evidence artifacts",
    )
    p_evidence.add_argument("path", help="path to project.yaml")
    p_evidence.add_argument("--root", default=".", help="repo root for live gh fetches")
    p_evidence.add_argument(
        "--pr", type=_positive_int, required=True, help="pull request number to verify"
    )
    p_evidence.add_argument(
        "--issue",
        type=_positive_int,
        default=None,
        help="linked issue number; otherwise inferred from PR body",
    )
    p_evidence.add_argument(
        "--review-comments",
        choices=("inline", "summary"),
        default="inline",
        help="review posting mode in the ship contract",
    )
    p_evidence.add_argument(
        "--reviewers",
        type=int,
        choices=(1, 2, 3),
        default=None,
        help="override the required reviewer verdict count",
    )
    _add_jury_flags(
        p_evidence,
        noun="the cross-vendor jury requirement",
        advisory_help="make an enabled jury advisory instead of required",
    )
    p_evidence.add_argument(
        "--jury-vendors",
        type=_nonnegative_int,
        default=None,
        help="distinct vendors that actually took part in the jury panel; "
        f"below {ship.MINIMUM_JURY_VENDORS} a gating jury is downgraded "
        "to advisory and no jury verdict is required. 0 covers a run "
        "where no agent returned output. Omit when the panel is unknown",
    )
    p_evidence.add_argument(
        "--require-distinct-vendors",
        action="store_true",
        help="require each review verdict to carry a distinct vendor "
        "(overrides the project knob; off by default)",
    )
    p_evidence.add_argument(
        "--phase",
        choices=evidence.PHASES,
        default=evidence.PHASE_ALL,
        help="which phase's evidence to require: pre-merge (review + "
        "gating jury, the s10 merge gate), post-merge (the s11 "
        "closure comments), or all (default)",
    )
    p_evidence.add_argument(
        "--require-armed",
        action="store_true",
        help="fail instead of passing when the gate is not armed, so a "
        "green result cannot mean 'checked nothing'; the operator "
        "waiver label remains the deliberate way to disarm",
    )
    p_evidence.add_argument(
        "--dry-run", action="store_true", help="emit the contract without requiring evidence"
    )
    p_evidence.add_argument(
        "--deferral",
        action="append",
        default=[],
        help="explicitly defer an evidence id, kind, or all",
    )
    p_evidence.add_argument(
        "--pr-comments-json", default=None, help="offline PR issue-comments JSON fixture"
    )
    p_evidence.add_argument(
        "--issue-comments-json", default=None, help="offline linked-issue comments JSON fixture"
    )
    p_evidence.add_argument(
        "--pr-reviews-json", default=None, help="offline PR reviews JSON fixture"
    )
    p_evidence.add_argument(
        "--pr-body-file",
        default=None,
        help="offline PR body fixture, used only to infer linked issue",
    )
    p_evidence.add_argument(
        "--ledger-jsonl",
        default=None,
        help="offline run-ledger JSONL fixture; otherwise the configured "
        "ledger under --root is read to enforce closure fidelity",
    )
    p_evidence.add_argument(
        "--changed-file",
        action="append",
        default=[],
        help="offline changed file path; repeat to derive tier from fixtures",
    )
    p_evidence.add_argument(
        "--head-sha", default=None, help="offline PR head SHA used to bind verdict evidence"
    )
    p_evidence.add_argument(
        "--head-ref", default=None, help="offline PR head branch used to detect ship provenance"
    )
    p_evidence.add_argument(
        "--pr-label",
        action="append",
        default=[],
        help="inject a PR label name (repeatable); merged with live labels. "
        "A live PR fetch still runs unless an offline fixture flag is "
        "also supplied",
    )
    p_evidence.add_argument(
        "--gate-label", default=None, help="override the legacy evidence arming label"
    )
    p_evidence.add_argument(
        "--waiver-label", default=None, help="override the operator-applied evidence waiver label"
    )
    _add_bench_args(p_evidence)
    p_evidence.add_argument("--json", action="store_true", help="emit structured JSON")
    p_evidence.set_defaults(func=_cmd_evidence_verify)

    p_vm = sub.add_parser(
        "verify-merge",
        help="confirm a merged PR's diff actually landed, and nothing else did",
    )
    p_vm.add_argument("path", help="path to project.yaml")
    p_vm.add_argument("--root", default=".", help="repo root for live gh fetches")
    p_vm.add_argument(
        "--pr", type=_positive_int, required=True, help="merged pull request number to verify"
    )
    p_vm.add_argument(
        "--merge-sha", default=None, help="merge commit SHA; read from the PR when omitted"
    )
    p_vm.add_argument(
        "--transport",
        choices=_TRANSPORT_CHOICES,
        default="auto",
        help="how to reach GitHub: auto probes GraphQL once, rest forces the REST API",
    )
    p_vm.add_argument("--json", action="store_true", help="emit structured JSON")
    p_vm.set_defaults(func=_cmd_verify_merge)

    p_scope = sub.add_parser(
        "scope-verify",
        help="compare the implementer's declared files against the live PR diff",
    )
    p_scope.add_argument("path", help="path to project.yaml")
    p_scope.add_argument("--root", default=".", help="repo root for live gh fetches")
    p_scope.add_argument(
        "--pr", type=_positive_int, required=True, help="pull request number to verify"
    )
    p_scope.add_argument(
        "--issue",
        type=_positive_int,
        default=None,
        help="linked issue number; otherwise inferred from PR body",
    )
    p_scope.add_argument(
        "--deferral",
        action="append",
        default=[],
        help="operator escape hatch; pass 'scope-waived' (or 'all') to "
        "accept scope creep for this run",
    )
    p_scope.add_argument(
        "--ledger-jsonl",
        default=None,
        help="offline run-ledger JSONL fixture; otherwise the configured "
        "ledger under --root is read for the declared scope",
    )
    p_scope.add_argument(
        "--changed-file",
        action="append",
        default=[],
        help="offline changed file path; repeat to supply the diff offline",
    )
    p_scope.add_argument(
        "--head-sha", default=None, help="offline PR head SHA recorded in the report"
    )
    p_scope.add_argument("--head-ref", default=None, help="offline PR head branch")
    p_scope.add_argument(
        "--pr-body-file",
        default=None,
        help="offline PR body fixture, used only to infer the linked issue",
    )
    p_scope.add_argument(
        "--pr-comments-json", default=None, help="offline PR issue-comments JSON fixture"
    )
    p_scope.add_argument(
        "--issue-comments-json", default=None, help="offline linked-issue comments JSON fixture"
    )
    p_scope.add_argument("--pr-reviews-json", default=None, help="offline PR reviews JSON fixture")
    p_scope.add_argument(
        "--pr-label", action="append", default=[], help="inject a PR label name (repeatable)"
    )
    p_scope.add_argument(
        "--dry-run", action="store_true", help="use offline inputs without a live gh fetch"
    )
    p_scope.add_argument("--json", action="store_true", help="emit structured JSON")
    p_scope.set_defaults(func=_cmd_scope_verify)

    p_verify_branch = sub.add_parser(
        "verify-branch",
        help="verify the s2 branch contract: up-to-date base + worktree isolation",
    )
    p_verify_branch.add_argument("path", help="path to project.yaml")
    p_verify_branch.add_argument(
        "--root", default=".", help="repo root for live git/gh fact gathering"
    )
    p_verify_branch.add_argument(
        "--pr", type=_positive_int, required=True, help="pull request number to verify"
    )
    p_verify_branch.add_argument(
        "--tolerance",
        type=_nonnegative_int,
        default=branchscope.DEFAULT_BASE_DISTANCE,
        help="commits the merge-base may sit behind the base tip before stale "
        f"(default {branchscope.DEFAULT_BASE_DISTANCE}; 0 is strict)",
    )
    p_verify_branch.add_argument(
        "--allow-stale-base",
        action="store_true",
        help="operator escape (consent scope git): downgrade a stale base from a "
        "failure to an advisory note, recorded on the report",
    )
    p_verify_branch.add_argument(
        "--offline", action="store_true", help="use only supplied facts; make no git/gh calls"
    )
    p_verify_branch.add_argument(
        "--head-sha", default=None, help="offline PR head SHA (otherwise fetched via gh)"
    )
    p_verify_branch.add_argument(
        "--head-ref", default=None, help="offline PR head branch (otherwise fetched via gh)"
    )
    p_verify_branch.add_argument(
        "--base-tip-sha", default=None, help="offline current origin/<base> tip SHA"
    )
    p_verify_branch.add_argument(
        "--merge-base-sha", default=None, help="offline merge-base of head and the base tip"
    )
    p_verify_branch.add_argument(
        "--base-distance",
        type=_nonnegative_int,
        default=None,
        help="offline commit distance merge-base..base-tip",
    )
    p_verify_branch.add_argument(
        "--worktree-path", default=None, help="offline working-tree path for the head branch"
    )
    p_verify_branch.add_argument(
        "--repo-root", default=None, help="offline repo root (primary checkout) path"
    )
    p_verify_branch.add_argument(
        "--linked-worktree",
        choices=("true", "false"),
        default=None,
        help="offline: is the head branch in a linked worktree?",
    )
    p_verify_branch.add_argument("--json", action="store_true", help="emit structured JSON")
    p_verify_branch.set_defaults(func=_cmd_verify_branch)

    p_status = sub.add_parser("status", help="show active/recent run progress")
    p_status.add_argument("path", help="path to project.yaml")
    p_status.add_argument(
        "--root", default=".", help="repo root for resolving checkpoint and ledger paths"
    )
    p_status.add_argument(
        "--live-branch",
        action="append",
        default=[],
        help="live branch name for orphan detection (repeatable)",
    )
    p_status.add_argument(
        "--live-pr",
        action="append",
        type=_positive_int,
        default=[],
        help="live pull-request number for orphan detection (repeatable)",
    )
    p_status.add_argument("--json", action="store_true", help="emit structured JSON")
    p_status.set_defaults(func=_cmd_status)

    p_checkpoint = sub.add_parser("checkpoint", help="read or write the resumable checkpoint")
    p_checkpoint.add_argument("path", help="path to project.yaml")
    p_checkpoint.add_argument(
        "--root", default=".", help="repo root for resolving the checkpoint path"
    )
    p_checkpoint.add_argument(
        "--write", action="store_true", help="write a checkpoint record instead of reading it"
    )
    p_checkpoint.add_argument("--run-id", default="run", help="run id for --write")
    p_checkpoint.add_argument(
        "--checkpoint-command",
        dest="checkpoint_command_name",
        choices=checkpoint.COMMANDS,
        default="ship",
        help="workflow command being checkpointed",
    )
    p_checkpoint.add_argument(
        "--step",
        choices=checkpoint.STEP_IDS,
        default="s0",
        help="current backbone step for --write",
    )
    p_checkpoint.add_argument(
        "--target", default=None, help="target text to store in the checkpoint"
    )
    p_checkpoint.add_argument(
        "--issue-queue",
        type=_positive_int,
        action="append",
        default=[],
        help="queued issue number; repeatable",
    )
    p_checkpoint.add_argument(
        "--active-issue", type=_positive_int, default=None, help="active issue number"
    )
    p_checkpoint.add_argument("--branch", default=None, help="recorded branch")
    p_checkpoint.add_argument("--worktree", default=None, help="recorded worktree path")
    p_checkpoint.add_argument(
        "--pull-request", type=_positive_int, default=None, help="recorded pull request number"
    )
    p_checkpoint.add_argument("--head-sha", default=None, help="recorded head SHA")
    p_checkpoint.add_argument(
        "--completed-step",
        choices=checkpoint.STEP_IDS,
        action="append",
        default=[],
        help="completed backbone step; repeatable",
    )
    p_checkpoint.add_argument("--last-gate", default=None, help="last completed gate id")
    p_checkpoint.add_argument("--last-review", default=None, help="last completed review marker")
    p_checkpoint.add_argument("--last-check", default=None, help="last completed CI/check marker")
    p_checkpoint.add_argument(
        "--jury-mode",
        default=None,
        help="resolved jury mode at this step (off/advisory/gating); "
        "lets a live consumer show jury status before run end",
    )
    p_checkpoint.add_argument(
        "--merge-state", choices=checkpoint.MERGE_STATES, default="not-started"
    )
    p_checkpoint.add_argument(
        "--capture-state", choices=checkpoint.CAPTURE_STATES, default="not-started"
    )
    p_checkpoint.add_argument(
        "--close-state", choices=checkpoint.CLOSE_STATES, default="not-started"
    )
    p_checkpoint.add_argument(
        "--stop-reason", default=None, help="why the run stopped at this checkpoint"
    )
    p_checkpoint.add_argument("--json", action="store_true", help="emit structured JSON")
    p_checkpoint.set_defaults(func=_cmd_checkpoint)

    p_activity = sub.add_parser(
        "activity",
        help="read/write the additive command-activity records (live board for non-ship commands)",
    )
    p_activity.add_argument("path", help="path to project.yaml")
    p_activity.add_argument("--root", default=".", help="repo root for resolving the activity dir")
    g_act = p_activity.add_mutually_exclusive_group()
    g_act.add_argument(
        "--write", action="store_true", help="write/update an activity record for --run-id"
    )
    g_act.add_argument(
        "--done", action="store_true", help="mark --run-id's activity record finished"
    )
    g_act.add_argument("--clear", action="store_true", help="remove --run-id's activity record")
    p_activity.add_argument(
        "--command",
        dest="activity_command_name",
        choices=flows.command_names(),
        default="ship",
        help="workflow command the activity belongs to",
    )
    p_activity.add_argument(
        "--run-id", default="run", help="run id keying the record (one file each)"
    )
    p_activity.add_argument(
        "--phase", default=None, help="current flow phase id for the command (--write)"
    )
    p_activity.add_argument(
        "--status", choices=activity.STATUSES, default="running", help="activity status for --write"
    )
    p_activity.add_argument(
        "--verdict",
        choices=activity.VERDICTS,
        default=None,
        help="verdict status for phase outcome (--write)",
    )
    p_activity.add_argument(
        "--issue", type=_positive_int, default=None, help="issue number to record"
    )
    p_activity.add_argument(
        "--pull-request", type=_positive_int, default=None, help="pull request number to record"
    )
    p_activity.add_argument("--note", default=None, help="optional free-text note")
    _rule = (
        "a stamp naming --agent or --model replaces the identity and drops what it does not "
        "restate; one naming neither keeps all (--write)"
    )
    for _flag, _what in (
        ("host", "host driving the run, e.g. 'Claude Code' (default: detected; always kept)"),
        ("agent", f"agent or delegate doing the work, e.g. claude, codex; {_rule}"),
        ("model", "model id, e.g. opus; replaces the identity like --agent"),
        ("effort", "reasoning effort, e.g. high; dropped by a stamp naming --agent or --model"),
    ):
        p_activity.add_argument(f"--{_flag}", default=None, help=_what)
    p_activity.add_argument("--json", action="store_true", help="emit structured JSON")
    p_activity.set_defaults(func=_cmd_activity)

    p_scratch = sub.add_parser(
        "scratch-dir", help="print (and create) the keel-owned scratch dir for transient artifacts"
    )
    p_scratch.add_argument("--root", default=".", help="repo root under which .keel/scratch lives")
    p_scratch.add_argument(
        "--no-create",
        dest="create",
        action="store_false",
        help="print the path without creating it",
    )
    p_scratch.set_defaults(func=_cmd_scratch_dir, create=True)

    p_gc = sub.add_parser(
        "gc", help="reclaim disposable runtime artifacts (empty scratch, prune old activity)"
    )
    p_gc.add_argument("path", help="path to project.yaml")
    p_gc.add_argument(
        "--root", default=".", help="repo root under which .keel runtime artifacts live"
    )
    p_gc.add_argument(
        "--keep-activity",
        type=_nonnegative_int,
        default=DEFAULT_GC_KEEP_ACTIVITY,
        help=f"activity records to keep, newest first (default {DEFAULT_GC_KEEP_ACTIVITY})",
    )
    p_gc.add_argument(
        "--no-scratch", dest="scratch", action="store_false", help="skip emptying .keel/scratch"
    )
    p_gc.add_argument(
        "--no-activity", dest="activity", action="store_false", help="skip pruning .keel/activity"
    )
    p_gc.add_argument(
        "--dry-run",
        action="store_true",
        help="report what would be reclaimed without removing anything",
    )
    p_gc.add_argument("--json", action="store_true", help="emit structured JSON")
    p_gc.set_defaults(func=_cmd_gc, scratch=True, activity=True)

    p_resume = sub.add_parser("resume", help="render a dry-run resume plan")
    p_resume.add_argument("path", help="path to project.yaml")
    p_resume.add_argument("--root", default=".", help="repo root for resolving the checkpoint path")
    p_resume.add_argument(
        "--live-pr-state",
        choices=checkpoint.LIVE_PR_STATES,
        default=None,
        help="override the observed live PR state (offline/fixture path)",
    )
    p_resume.add_argument(
        "--live-worktree-state",
        choices=checkpoint.LIVE_WORKTREE_STATES,
        default=None,
        help="override the observed live worktree state (offline/fixture path)",
    )
    p_resume.add_argument(
        "--no-observe",
        action="store_true",
        help="do not read git/gh; treat unsupplied live state as unknown",
    )
    p_resume.add_argument("--json", action="store_true", help="emit structured JSON")
    p_resume.set_defaults(func=_cmd_resume)

    _add_ship_parser(
        sub.add_parser("ship", help="dry ship assessment (tier, window, gates, decision)"),
        command="ship",
    )

    p_implement = sub.add_parser(
        "implement",
        help="standalone implement-step preflight contract",
    )
    p_implement.add_argument("path", help="path to project.yaml")
    p_implement.add_argument("issue", type=_positive_int, help="issue number to implement")
    p_implement.add_argument("--root", default=".", help="repo root for git and extensions")
    p_implement.add_argument(
        "--delegate", default=None, help="explicit implementer delegate override"
    )
    p_implement.add_argument(
        "--dry-run", action="store_true", help="explicitly mark the assessment as non-mutating"
    )
    p_implement.add_argument(
        "--live", action="store_true", help="render a live preflight and fail if consent is missing"
    )
    p_implement.add_argument(
        "--approve-scope",
        action="append",
        default=[],
        help="approve a consent scope for this run; repeat or comma-separate",
    )
    p_implement.add_argument(
        "--operator",
        default=None,
        help="operator identifier to include in an approved consent record",
    )
    p_implement.add_argument(
        "--consent-mode",
        choices=consent.CONSENT_MODES,
        default=None,
        help="operator consent mode: explicit, standing, or agent",
    )
    p_implement.add_argument(
        "--target", default=None, help="additional target text for the consent prompt"
    )
    p_implement.add_argument(
        "--issue-title",
        default=None,
        help="issue title to include in the intake/readiness contract",
    )
    p_implement.add_argument(
        "--issue-body",
        default=None,
        help="issue body markdown to include in the intake/readiness contract",
    )
    p_implement.add_argument(
        "--issue-label",
        action="append",
        default=[],
        help="issue label for intake/readiness; repeat or comma-separate",
    )
    p_implement.add_argument("--json", action="store_true", help="emit structured JSON")
    p_implement.set_defaults(func=_cmd_standalone, standalone_command="implement")

    p_ci = sub.add_parser(
        "ci-check",
        help="standalone read-only CI diagnostic preflight contract",
    )
    p_ci.add_argument("path", help="path to project.yaml")
    p_ci.add_argument("--root", default=".", help="repo root for capability checks")
    p_ci.add_argument(
        "--pr",
        type=_positive_int,
        default=None,
        help="PR number whose latest checks should be diagnosed",
    )
    p_ci.add_argument(
        "--target", default=None, help="target text to include in the diagnostic contract"
    )
    p_ci.add_argument("--json", action="store_true", help="emit structured JSON")
    p_ci.set_defaults(func=_cmd_standalone, standalone_command="ci-check")

    p_morning = sub.add_parser(
        "morning",
        help="standalone daily-brief preflight contract",
    )
    p_morning.add_argument("path", help="path to project.yaml")
    p_morning.add_argument("--root", default=".", help="repo root for capability checks")
    p_morning.add_argument(
        "--since", default=None, help="optional brief window start label or timestamp"
    )
    p_morning.add_argument(
        "--target", default=None, help="target text to include in the morning contract"
    )
    p_morning.add_argument(
        "--dry-run", action="store_true", help="explicitly mark the assessment as non-mutating"
    )
    p_morning.add_argument(
        "--live", action="store_true", help="render a live preflight and fail if consent is missing"
    )
    p_morning.add_argument(
        "--approve-scope",
        action="append",
        default=[],
        help="approve a consent scope for this run; repeat or comma-separate",
    )
    p_morning.add_argument(
        "--operator",
        default=None,
        help="operator identifier to include in an approved consent record",
    )
    p_morning.add_argument(
        "--consent-mode",
        choices=consent.CONSENT_MODES,
        default=None,
        help="operator consent mode: explicit, standing, or agent",
    )
    p_morning.add_argument("--json", action="store_true", help="emit structured JSON")
    p_morning.set_defaults(func=_cmd_standalone, standalone_command="morning")

    p_wrap = sub.add_parser(
        "wrap",
        help="standalone session-wrap preflight contract",
    )
    p_wrap.add_argument("path", help="path to project.yaml")
    p_wrap.add_argument(
        "title",
        nargs="?",
        default=None,
        help="optional PR title override to include in the contract",
    )
    p_wrap.add_argument("--root", default=".", help="repo root for git and capability checks")
    p_wrap.add_argument("--since", default=None, help="optional session start label or timestamp")
    p_wrap.add_argument(
        "--target", default=None, help="target text to include in the wrap contract"
    )
    p_wrap.add_argument(
        "--dry-run", action="store_true", help="explicitly mark the assessment as non-mutating"
    )
    p_wrap.add_argument(
        "--live", action="store_true", help="render a live preflight and fail if consent is missing"
    )
    p_wrap.add_argument(
        "--approve-scope",
        action="append",
        default=[],
        help="approve a consent scope for this run; repeat or comma-separate",
    )
    p_wrap.add_argument(
        "--operator",
        default=None,
        help="operator identifier to include in an approved consent record",
    )
    p_wrap.add_argument(
        "--consent-mode",
        choices=consent.CONSENT_MODES,
        default=None,
        help="operator consent mode: explicit, standing, or agent",
    )
    p_wrap.add_argument("--json", action="store_true", help="emit structured JSON")
    p_wrap.set_defaults(func=_cmd_standalone, standalone_command="wrap")

    p_work_block = sub.add_parser(
        "work-block",
        help="standalone daytime multi-issue work-block preflight contract",
    )
    p_work_block.add_argument("path", help="path to project.yaml")
    p_work_block.add_argument(
        "issues", nargs="*", type=_positive_int, help="explicit issue numbers to process in order"
    )
    p_work_block.add_argument("--root", default=".", help="repo root for git and capability checks")
    p_work_block.add_argument(
        "--queue",
        default=None,
        help=("project queue selector to use when no explicit issues are given"),
    )
    p_work_block.add_argument(
        "--max",
        dest="max_items",
        type=_positive_int,
        default=None,
        help="maximum issues to attempt in this work block",
    )
    p_work_block.add_argument(
        "--hours", type=float, default=None, help="optional time budget in hours"
    )
    p_work_block.add_argument(
        "--review-comments",
        choices=("inline", "summary"),
        default="inline",
        help="review posting mode to pass through ship handoffs",
    )
    p_work_block.add_argument(
        "--reviewers",
        type=int,
        choices=(1, 2, 3),
        default=None,
        help="reviewer override for ship handoff contracts",
    )
    _add_staffing_args(p_work_block)
    p_work_block.add_argument(
        "--target", default=None, help="target text to include in the work-block contract"
    )
    p_work_block.add_argument(
        "--dry-run", action="store_true", help="explicitly mark the assessment as non-mutating"
    )
    p_work_block.add_argument(
        "--live", action="store_true", help="render a live preflight and fail if consent is missing"
    )
    p_work_block.add_argument(
        "--approve-scope",
        action="append",
        default=[],
        help="approve a consent scope for this run; repeat or comma-separate",
    )
    p_work_block.add_argument(
        "--operator",
        default=None,
        help="operator identifier to include in an approved consent record",
    )
    p_work_block.add_argument(
        "--consent-mode",
        choices=consent.CONSENT_MODES,
        default=None,
        help="operator consent mode: explicit, standing, or agent",
    )
    _add_wizard_arguments(p_work_block)
    p_work_block.add_argument("--json", action="store_true", help="emit structured JSON")
    p_work_block.set_defaults(func=_cmd_standalone, standalone_command="work-block")

    p_overnight = sub.add_parser(
        "overnight",
        help="standalone overnight-session preflight contract",
    )
    p_overnight.add_argument("path", help="path to project.yaml")
    p_overnight.add_argument(
        "hours", nargs="?", type=float, default=None, help="optional time budget in hours"
    )
    p_overnight.add_argument("--root", default=".", help="repo root for git and capability checks")
    p_overnight.add_argument(
        "--max",
        dest="max_items",
        type=_positive_int,
        default=None,
        help="maximum issues to attempt in this session",
    )
    p_overnight.add_argument(
        "--review-comments",
        choices=("inline", "summary"),
        default="inline",
        help="review posting mode to pass through ship handoffs",
    )
    p_overnight.add_argument(
        "--reviewers",
        type=int,
        choices=(1, 2, 3),
        default=None,
        help="reviewer override for ship handoff contracts",
    )
    _add_staffing_args(p_overnight)
    p_overnight.add_argument(
        "--target", default=None, help="target text to include in the overnight contract"
    )
    p_overnight.add_argument(
        "--dry-run", action="store_true", help="explicitly mark the assessment as non-mutating"
    )
    p_overnight.add_argument(
        "--live", action="store_true", help="render a live preflight and fail if consent is missing"
    )
    p_overnight.add_argument(
        "--approve-scope",
        action="append",
        default=[],
        help="approve a consent scope for this run; repeat or comma-separate",
    )
    p_overnight.add_argument(
        "--operator",
        default=None,
        help="operator identifier to include in an approved consent record",
    )
    p_overnight.add_argument(
        "--consent-mode",
        choices=consent.CONSENT_MODES,
        default=None,
        help="operator consent mode: explicit, standing, or agent",
    )
    p_overnight.add_argument("--json", action="store_true", help="emit structured JSON")
    p_overnight.set_defaults(func=_cmd_standalone, standalone_command="overnight")

    p_regression = sub.add_parser(
        "regression",
        help="standalone scan-and-file regression preflight contract",
    )
    p_regression.add_argument("path", help="path to project.yaml")
    p_regression.add_argument("--root", default=".", help="repo root for git/capability checks")
    p_regression.add_argument(
        "--scope",
        choices=("full", "changed", "since"),
        default="full",
        help="scan scope to include in the preflight target",
    )
    p_regression.add_argument(
        "--since", default=None, help="optional ref or timestamp when --scope since is used"
    )
    p_regression.add_argument(
        "--target", default=None, help="target text to include in the regression contract"
    )
    p_regression.add_argument(
        "--dry-run", action="store_true", help="explicitly mark the assessment as non-mutating"
    )
    p_regression.add_argument(
        "--live", action="store_true", help="render a live preflight and fail if consent is missing"
    )
    p_regression.add_argument(
        "--approve-scope",
        action="append",
        default=[],
        help="approve a consent scope for this run; repeat or comma-separate",
    )
    p_regression.add_argument(
        "--operator",
        default=None,
        help="operator identifier to include in an approved consent record",
    )
    p_regression.add_argument(
        "--consent-mode",
        choices=consent.CONSENT_MODES,
        default=None,
        help="operator consent mode: explicit, standing, or agent",
    )
    p_regression.add_argument("--json", action="store_true", help="emit structured JSON")
    p_regression.set_defaults(func=_cmd_standalone, standalone_command="regression")

    p_review_all_day = sub.add_parser(
        "review-all-day",
        help="standalone time-window scan-and-file preflight contract",
    )
    p_review_all_day.add_argument("path", help="path to project.yaml")
    p_review_all_day.add_argument(
        "days", nargs="?", type=_positive_int, default=1, help="number of merge-window days to scan"
    )
    p_review_all_day.add_argument("--root", default=".", help="repo root for git/capability checks")
    p_review_all_day.add_argument(
        "--target", default=None, help="target text to include in the review-all-day contract"
    )
    p_review_all_day.add_argument(
        "--dry-run", action="store_true", help="explicitly mark the assessment as non-mutating"
    )
    p_review_all_day.add_argument(
        "--live", action="store_true", help="render a live preflight and fail if consent is missing"
    )
    p_review_all_day.add_argument(
        "--approve-scope",
        action="append",
        default=[],
        help=("approve a consent scope for this run; repeat or comma-separate"),
    )
    p_review_all_day.add_argument(
        "--operator",
        default=None,
        help=("operator identifier to include in an approved consent record"),
    )
    p_review_all_day.add_argument(
        "--consent-mode",
        choices=consent.CONSENT_MODES,
        default=None,
        help="operator consent mode: explicit, standing, or agent",
    )
    p_review_all_day.add_argument("--json", action="store_true", help="emit structured JSON")
    p_review_all_day.set_defaults(func=_cmd_standalone, standalone_command="review-all-day")

    p_caps = sub.add_parser("capabilities", help="print runtime capability report")
    p_caps.add_argument("--root", default=".", help="repo root for capability checks")
    p_caps.add_argument(
        "--project",
        dest="path",
        default=None,
        help="optional project.yaml to evaluate requirements",
    )
    p_caps.add_argument(
        "--for",
        dest="for_command",
        default="ship",
        help="command requirement to evaluate when --project is set",
    )
    p_caps.add_argument(
        "--pr", type=int, default=None, help="PR number for ship capability requirements"
    )
    p_caps.add_argument("--json", action="store_true", help="emit structured JSON")
    p_caps.set_defaults(func=_cmd_capabilities)

    p_doctor = sub.add_parser(
        "doctor",
        help="read-only diagnostics: CLI/adapter drift, orphans, core_version, state, "
        "policy labels (--fix creates missing labels)",
    )
    p_doctor.add_argument(
        "path",
        nargs="?",
        default=None,
        help="optional project.yaml (enables core_version + state checks)",
    )
    p_doctor.add_argument("--root", default=".", help="project root to inspect")
    p_doctor.add_argument(
        "--offline",
        action="store_true",
        help="skip the network reads: the PyPI latest-version check (latest reported as "
        "unknown), `gh auth status` and the repository-label read (both reported skipped)",
    )
    p_doctor.add_argument(
        "--strict",
        action="store_true",
        help="exit non-zero when any check fails (default: advisory, exit 0)",
    )
    p_doctor.add_argument(
        "--providers",
        action="store_true",
        help="probe every provider keel can dispatch to (agent CLIs, hosted APIs, "
        "local models, delegate profiles, and ~/.keel/providers.yaml)",
    )
    # Same flag, same precedence, same wording as `delegate run` (#1130). Without it
    # `doctor --providers` read the default path whatever the operator passed, so a
    # registry at a scratch path reported as an empty one — the check that answers
    # "can this machine reach the provider I just configured?" answering about a
    # different file, with nothing to say so.
    p_doctor.add_argument(
        "--registry", default=None, help="provider registry path (default $KEEL_PROVIDERS)"
    )
    p_doctor.add_argument(
        "--fix",
        action="store_true",
        help="create the declared labels missing from the repository (consent-gated)",
    )
    p_doctor.add_argument(
        "--approve-scope",
        action="append",
        default=[],
        help="approve a consent scope for --fix; repeat or comma-separate",
    )
    p_doctor.add_argument(
        "--operator",
        default=None,
        help="operator identifier to include in an approved consent record",
    )
    p_doctor.add_argument(
        "--consent-mode",
        choices=consent.CONSENT_MODES,
        default=None,
        help="operator consent mode: explicit, standing, or agent",
    )
    p_doctor.add_argument("--json", action="store_true", help="emit structured JSON")
    p_doctor.set_defaults(func=_cmd_doctor)

    p_delegate = sub.add_parser(
        "delegate",
        help="dispatch a delegate run (one executor for every transport)",
    )
    p_delegate_sub = p_delegate.add_subparsers(dest="delegate_command", metavar="<subcommand>")

    p_dr = p_delegate_sub.add_parser("run", help="run one delegate and print the JSON contract")
    p_dr.add_argument(
        "--provider",
        required=True,
        help="provider token: a name, or vendor:model (e.g. agy:gemini-3.8-flash, "
        "anthropic-api:claude-opus-4-5, a delegate_profiles entry, a registry entry)",
    )
    p_dr.add_argument(
        "--role",
        required=True,
        choices=delegate.ROLES,
        help="review/gate/chair run read-only; implement/fix run tool-enabled",
    )
    p_dr.add_argument("--prompt-file", default=None, help="file holding the delegate's brief")
    p_dr.add_argument("--prompt", default=None, help="brief text passed inline")
    p_dr.add_argument(
        "--quota-wait",
        type=_nonnegative_int,
        default=None,
        help="maximum seconds to wait and retry on retryable quota errors (default: 60)",
    )
    p_dr.add_argument("--cwd", default=None, help="working directory for the delegate")
    p_dr.add_argument(
        "--timeout",
        type=_positive_int,
        default=delegate.DEFAULT_TIMEOUT_S,
        help=f"wall-clock seconds (default {delegate.DEFAULT_TIMEOUT_S})",
    )
    p_dr.add_argument(
        "--effort",
        choices=delegate.EFFORTS,
        default=None,
        help="reasoning effort, mapped per vendor; a vendor that cannot express it "
        "reports effort_applied: false with a warning",
    )
    p_dr.add_argument("--model", default=None, help="model override (wins over provider:model)")
    p_dr.add_argument("--root", default=".", help="project root holding .keel/state/")
    p_dr.add_argument(
        "--project", dest="path", default=None, help="project.yaml holding delegate_profiles"
    )
    p_dr.add_argument(
        "--registry", default=None, help="provider registry path (default $KEEL_PROVIDERS)"
    )
    p_dr.add_argument("--run-id", default=None, help="stable id for a detached run")
    p_dr.add_argument(
        "--activity-run-id",
        default=None,
        help="add the token counts a hosted API reports to this run's activity record, "
        "so keel cost-report counts the run as measured",
    )
    p_dr.add_argument(
        "--detach",
        action="store_true",
        help="start the run in the background and return immediately; collect it with "
        "keel delegate wait <run-id>",
    )
    p_dr.add_argument(
        "--print-argv",
        action="store_true",
        help="resolve the plan and print it as JSON (argv included) without running or "
        "recording anything; registry warnings and clashes go to stderr; wins over --detach",
    )
    p_dr.add_argument(
        "--json",
        action="store_true",
        help="accepted for symmetry; the run contract is JSON either way",
    )
    p_dr.add_argument("--_child", dest="child", action="store_true", help=argparse.SUPPRESS)
    p_dr.set_defaults(func=_cmd_delegate_run)

    p_dw = p_delegate_sub.add_parser("wait", help="block until a detached run finishes")
    p_dw.add_argument("run_id", help="the run id printed by --detach")
    p_dw.add_argument("--root", default=".", help="project root holding .keel/state/")
    p_dw.add_argument(
        "--timeout",
        type=_positive_int,
        default=None,
        help="give up after N seconds (default: wait indefinitely)",
    )
    p_dw.add_argument(
        "--json", action="store_true", help="accepted for symmetry; the result is JSON either way"
    )
    p_dw.set_defaults(func=_cmd_delegate_wait)

    p_ds = p_delegate_sub.add_parser("status", help="list detached delegate runs")
    p_ds.add_argument("--root", default=".", help="project root holding .keel/state/")
    p_ds.add_argument("--json", action="store_true", help="emit structured JSON")
    p_ds.set_defaults(func=_cmd_delegate_status)

    p_proj = sub.add_parser(
        "project-commands", help="list project-provided commands declared by policy"
    )
    p_proj.add_argument("path", help="path to project.yaml")
    p_proj.add_argument("--json", action="store_true", help="emit structured JSON")
    p_proj.set_defaults(func=_cmd_project_commands)

    p_init = sub.add_parser("init", help="scaffold a default .keel/project.yaml for this repo")
    p_init.add_argument("--root", default=".", help="repo root to scaffold into")
    p_init.add_argument("--force", action="store_true", help="overwrite an existing config")
    p_init.add_argument("--wizard", action="store_true", help="prompt for values interactively")
    p_init.add_argument(
        "--auto", action="store_true", help="smart auto-detect stack and gates without prompts"
    )
    p_init.set_defaults(func=_cmd_init)

    p_setup = sub.add_parser(
        "setup",
        help="scaffold config, install adapters, validate, and render the plan",
    )
    p_setup.add_argument("--root", default=".", help="project root to set up")
    p_setup.add_argument(
        "--adapter-target",
        choices=("all", *install.TARGETS),
        default="all",
        help="adapter surface to install (default: all)",
    )
    p_setup.add_argument(
        "--force",
        action="store_true",
        help="overwrite existing config and generated adapters",
    )
    p_setup.add_argument("--wizard", action="store_true", help="prompt for config values")
    p_setup.set_defaults(func=_cmd_setup)

    p_ia = sub.add_parser("install-adapter", help="install the /keel:<command> adapters")
    p_ia.add_argument(
        "agent", help=f"'all', 'plugin', 'site', or one of: {', '.join(install.TARGETS)}"
    )
    p_ia.add_argument("--root", default=".", help="project root to install into")
    p_ia.add_argument("--force", action="store_true", help="overwrite existing adapters")
    p_ia.set_defaults(func=_cmd_install_adapter)

    p_as = sub.add_parser("adapter-status", help="report generated adapter freshness")
    p_as.add_argument(
        "agent",
        nargs="?",
        default="all",
        help=f"'all' or one of: {', '.join(install.STATUS_TARGETS)}",
    )
    p_as.add_argument("--root", default=".", help="project root to inspect")
    p_as.add_argument(
        "--include-unmanaged",
        action="store_true",
        help="also report marker-less command-like surfaces (heuristic, opt-in)",
    )
    p_as.add_argument(
        "--json",
        action="store_true",
        help="emit adapter freshness + orphan/unmanaged findings as JSON",
    )
    p_as.set_defaults(func=_cmd_adapter_status)

    p_ua = sub.add_parser("update-adapter", help="safely update generated adapters")
    p_ua.add_argument(
        "agent", nargs="?", default="all", help=f"'all' or one of: {', '.join(install.TARGETS)}"
    )
    p_ua.add_argument("--root", default=".", help="project root to update")
    p_ua.add_argument("--dry-run", action="store_true", help="show planned updates only")
    p_ua.set_defaults(func=_cmd_update_adapter)

    p_sync = sub.add_parser("sync", help="sync generated adapters with the installed keel package")
    p_sync.add_argument("--root", default=".", help="project root to update")
    p_sync.add_argument(
        "--target",
        choices=("all", *install.TARGETS),
        default="all",
        help="adapter surface to sync (default: all)",
    )
    p_sync.add_argument("--dry-run", action="store_true", help="show planned updates only")
    p_sync.set_defaults(func=_cmd_sync)

    p_lw = sub.add_parser(
        "install-legacy-wrappers",
        help="install thin legacy command wrappers that delegate to /keel:<command>",
    )
    p_lw.add_argument("agent", help=f"'all' or one of: {', '.join(install.LEGACY_TARGETS)}")
    p_lw.add_argument("--root", default=".", help="project root to install into")
    p_lw.add_argument("--force", action="store_true", help="overwrite existing wrappers")
    p_lw.add_argument(
        "--parity-matrix",
        default="docs/keel/parity-matrix.md",
        help="markdown parity matrix whose ready rows allow wrapper generation",
    )
    p_lw.add_argument(
        "--command",
        action="append",
        type=_parse_legacy_mapping,
        default=[],
        metavar="LEGACY=KEEL",
        help="install one wrapper mapping; repeat for multiple commands",
    )
    p_lw.set_defaults(func=_cmd_install_legacy_wrappers)

    p_sp = sub.add_parser(
        "swarm-plan",
        help="render conflict-free DAG waves and clusters for a swarm of issues",
    )
    p_sp.add_argument("path", help="path to project.yaml")
    # Accepted for parity with every sibling that takes a `path`, and because the
    # published Action builds one argv shape for all of them — `<config> --root .`
    # plus the command's own flags. `swarm-plan` was the only subcommand whose
    # parser refused it, so `command: swarm-plan` exited 2 with
    # `unrecognized arguments: --root .` (#1153). Since #1274 it is also where the
    # plan reads each issue from: `gh issue view` runs in this directory, so the repo
    # it resolves is the one the plan is for.
    p_sp.add_argument("--root", default=".", help="repo root; gh reads the issues from here")
    p_sp.add_argument(
        "--issues", default=None, help="comma-separated issue numbers (e.g. 101,102,103)"
    )
    p_sp.add_argument(
        "--issue",
        type=_positive_int,
        action="append",
        default=[],
        help="specific issue number; repeat for multiple",
    )
    p_sp.add_argument(
        "--declared-file",
        action="append",
        default=[],
        help="declared file path for a single issue; repeat for multiple",
    )
    _add_issue_scope_arg(p_sp)
    p_sp.add_argument("--issue-title", default=None, help="issue title")
    p_sp.add_argument("--issue-body", default=None, help="issue body markdown")
    p_sp.add_argument(
        "--issue-label", action="append", default=[], help="issue label; repeat or comma-separate"
    )
    p_sp.add_argument("--swarm-id", default=None, help="custom swarm ID")
    _add_staffing_args(p_sp, reviewers=True)
    p_sp.add_argument("--tree", action="store_true", help="render visual ASCII/Unicode DAG tree")
    p_sp.add_argument("--json", action="store_true", help="emit structured JSON")
    p_sp.set_defaults(func=_cmd_swarm_plan)

    p_ss = sub.add_parser(
        "swarm-status",
        help="display live/recent swarm execution status and cluster dashboard",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "exit codes:\n"
            "  0  the run was read, or no --swarm-id was given and no run exists\n"
            "     (nothing in flight; --json prints {})\n"
            "  1  the run's state file exists but cannot be read, or --swarm-id names no run\n"
            "     (--json prints {swarm_id, error_code, error}, never {}); or the config\n"
            "     does not load\n"
            "with --orphans / --clean: 0 when listed (and every removal succeeded); 1 when\n"
            "git cannot list them or a removal failed"
        ),
    )
    p_ss.add_argument("path", help="path to project.yaml")
    p_ss.add_argument("--root", default=".", help="repo root for state")
    p_ss.add_argument("--swarm-id", default=None, help="specific swarm execution ID")
    p_ss.add_argument(
        "--orphans",
        action="store_true",
        help=(
            "list the worktrees, directories and swarm/<id>/<cluster> branches swarm runs "
            "left behind, and what --clean would do to each"
        ),
    )
    p_ss.add_argument(
        "--clean",
        action="store_true",
        help=(
            "remove the leftovers --orphans marks remove: never an unfinished run's unless "
            "--swarm-id names it, never a pushed branch, nothing outside keel's swarm paths"
        ),
    )
    p_ss.add_argument("--json", action="store_true", help="emit structured JSON")
    p_ss.set_defaults(func=_cmd_swarm_status)

    p_sr = sub.add_parser(
        "swarm-run",
        help=(
            "EXPERIMENTAL: dry, a keel ship assessment per cluster (one at a time in this "
            "checkout); --live, each cluster's implementer seat in its own worktree, then a "
            "commit, the gates, a push and one pull request per cluster, under consent"
        ),
    )
    p_sr.add_argument("path", help="path to project.yaml")
    p_sr.add_argument("--root", default=".", help="repo root for git, gates + extensions")
    p_sr.add_argument(
        "--issues", default=None, help="comma-separated issue numbers (e.g. 101,102,103)"
    )
    p_sr.add_argument(
        "--issue",
        type=_positive_int,
        action="append",
        default=[],
        help="specific issue number; repeat for multiple",
    )
    p_sr.add_argument(
        "--declared-file",
        action="append",
        default=[],
        help="declared file path for a single issue; repeat for multiple",
    )
    _add_issue_scope_arg(p_sr)
    p_sr.add_argument("--issue-title", default=None, help="issue title")
    p_sr.add_argument("--issue-body", default=None, help="issue body markdown")
    p_sr.add_argument(
        "--issue-label", action="append", default=[], help="issue label; repeat or comma-separate"
    )
    p_sr.add_argument("--swarm-id", default=None, help="custom swarm ID")
    _add_staffing_args(p_sr, reviewers=True)
    p_sr.add_argument(
        "--max-workers",
        type=_positive_int,
        default=4,
        help=(
            "parallel live workers, each in its own worktree and each an agent CLI that may "
            "call its provider's API (default: 4); size it to your quota and machine. A dry "
            "run runs one at a time"
        ),
    )
    p_sr.add_argument(
        "--worker-timeout",
        type=_positive_int,
        default=None,
        metavar="SECONDS",
        help=(
            "wall-clock seconds each worker's keel ship may run before it is killed and "
            "reported timed out (default: knobs.gate_timeout_s + knobs.jury_timeout_s)"
        ),
    )
    p_sr.add_argument(
        "--live",
        action="store_true",
        help=(
            "implement each cluster through its implementer seat, then commit, gate, push "
            "and open one PR per cluster; needs the operator's consent (#1400)"
        ),
    )
    p_sr.add_argument(
        "--approve-scope",
        action="append",
        default=[],
        help="approve a consent scope for the live run's workers (filesystem, git, github)",
    )
    p_sr.add_argument("--operator", default=None, help="who consents; recorded with the delegation")
    p_sr.add_argument(
        "--consent-mode", choices=consent.CONSENT_MODES, default=None, help="operator consent mode"
    )
    p_sr.add_argument("--tree", action="store_true", help="render visual DAG tree")
    p_sr.add_argument("--json", action="store_true", help="emit structured JSON")
    p_sr.set_defaults(func=_cmd_swarm_run)

    p_sl = sub.add_parser(
        "swarm-land",
        help=(
            "EXPERIMENTAL: merge each cluster's pull request in a wave through keel merge "
            "(window, lock, evidence, head pin), holding any cluster it refuses"
        ),
    )
    p_sl.add_argument("path", help="path to project.yaml")
    p_sl.add_argument("--root", default=".", help="repo root for git, gates + extensions")
    p_sl.add_argument(
        "--wave", type=_positive_int, default=1, help="wave index to land (default: 1)"
    )
    p_sl.add_argument(
        "--issues", default=None, help="comma-separated issue numbers (e.g. 101,102,103)"
    )
    p_sl.add_argument(
        "--issue",
        type=_positive_int,
        action="append",
        default=[],
        help="specific issue number; repeat for multiple",
    )
    p_sl.add_argument(
        "--declared-file",
        action="append",
        default=[],
        help="declared file path for a single issue; repeat for multiple",
    )
    _add_issue_scope_arg(p_sl)
    p_sl.add_argument("--issue-title", default=None, help="issue title")
    p_sl.add_argument("--issue-body", default=None, help="issue body markdown")
    p_sl.add_argument(
        "--issue-label", action="append", default=[], help="issue label; repeat or comma-separate"
    )
    p_sl.add_argument("--swarm-id", default=None, help="custom swarm ID")
    _add_staffing_args(p_sl, reviewers=True)
    p_sl.add_argument(
        "--live",
        action="store_true",
        help="merge the pull requests; without it, each goes through keel merge --dry-run",
    )
    p_sl.add_argument(
        "--transport",
        choices=_TRANSPORT_CHOICES,
        default="auto",
        help="keel merge's --transport for every cluster's merge",
    )
    p_sl.add_argument(
        "--approve-scope",
        action="append",
        default=[],
        help="approve a consent scope for keel merge (it asks for consent, dry run or live)",
    )
    p_sl.add_argument("--operator", default=None, help="operator identifier for consent evidence")
    p_sl.add_argument(
        "--consent-mode", choices=consent.CONSENT_MODES, default=None, help="operator consent mode"
    )
    p_sl.add_argument("--json", action="store_true", help="emit structured JSON")
    p_sl.set_defaults(func=_cmd_swarm_land)

    p_srv = sub.add_parser(
        "swarm-review",
        help=(
            "EXPERIMENTAL: review each cluster pull request of a wave with the cluster's own "
            "reviewer seats, read-only, and post their verdicts pinned to the head (#1423)"
        ),
    )
    p_srv.add_argument("path", help="path to project.yaml")
    p_srv.add_argument("--root", default=".", help="repo root for git and the swarm state")
    p_srv.add_argument(
        "--wave", type=_positive_int, default=1, help="wave index to review (default: 1)"
    )
    p_srv.add_argument(
        "--swarm-id", default=None, help="the swarm run to review (default: the newest)"
    )
    p_srv.add_argument(
        "--review-delegate",
        action="append",
        default=[],
        metavar="PROVIDER",
        help="per-run reviewer override, positional per slot; repeatable",
    )
    p_srv.add_argument(
        "--reviewers",
        type=int,
        choices=(1, 2, 3),
        default=None,
        help="override the reviewer count; passed to keel review as its own --reviewers",
    )
    p_srv.add_argument(
        "--max-workers",
        type=_positive_int,
        default=3,
        help="reviewer seats of one cluster run at once (default: 3)",
    )
    p_srv.add_argument(
        "--seat-timeout",
        type=_positive_int,
        default=delegate.DEFAULT_TIMEOUT_S,
        metavar="SECONDS",
        help=(
            "wall-clock seconds each seat may run, as keel delegate run --timeout "
            f"(default: {delegate.DEFAULT_TIMEOUT_S})"
        ),
    )
    p_srv.add_argument(
        "--live",
        action="store_true",
        help="run the seats and post their verdicts; without it, print who would review what",
    )
    p_srv.add_argument(
        "--approve-scope",
        action="append",
        default=[],
        help="approve a consent scope for the live run (filesystem, git, github)",
    )
    p_srv.add_argument("--operator", default=None, help="who consents; recorded with the posts")
    p_srv.add_argument(
        "--consent-mode", choices=consent.CONSENT_MODES, default=None, help="operator consent mode"
    )
    p_srv.add_argument("--json", action="store_true", help="emit structured JSON")
    p_srv.set_defaults(func=_cmd_swarm_review)

    p_canary = sub.add_parser(
        "canary",
        help="monitor post-merge health signals and guard against regressions",
    )
    p_canary.add_argument("path", help="path to project.yaml")
    p_canary.add_argument("--root", default=".", help="repo root for git and gates")
    p_canary.add_argument("--pr", type=int, default=None, help="PR number being monitored")
    p_canary.add_argument("--commit", default=None, help="target merge commit SHA")
    p_canary.add_argument(
        "--duration", type=_positive_int, default=1, help="monitoring duration in minutes"
    )
    p_canary.add_argument("--health-cmd", default=None, help="custom health probe command")
    p_canary.add_argument(
        "--auto-revert", action="store_true", help="automatically revert merge commit on failure"
    )
    p_canary.add_argument("--json", action="store_true", help="emit structured JSON")
    p_canary.set_defaults(func=_cmd_canary)

    p_rb = sub.add_parser(
        "rollback",
        help="atomically revert a merge commit",
    )
    p_rb.add_argument("commit", help="merge commit SHA to revert")
    p_rb.add_argument("--root", default=".", help="repo root")
    p_rb.add_argument("--json", action="store_true", help="emit structured JSON")
    p_rb.set_defaults(func=_cmd_rollback)

    p_cost = sub.add_parser(
        "cost-report",
        help="report recorded or estimated token counts, estimated USD cost, and model analytics",
    )
    p_cost.add_argument("--root", default=".", help="repo root containing .keel/activity")
    p_cost.add_argument("--json", action="store_true", help="emit structured JSON")
    p_cost.set_defaults(func=_cmd_cost_report)

    p_sb = sub.add_parser(
        "stale-blockers",
        help=(
            "list open PRs whose stated blocker (PR merged, issue completed, tag created) "
            "has cleared, was abandoned or could not be checked"
        ),
    )
    p_sb.add_argument("--root", default=".", help="repo root (the checkout `gh` reads)")
    p_sb.add_argument(
        "--limit", type=_positive_int, default=200, help="open PRs to read (default 200)"
    )
    p_sb.add_argument("--json", action="store_true", help="emit structured JSON")
    p_sb.set_defaults(func=_cmd_stale_blockers)

    return parser


def _add_jury_flags(parser: argparse.ArgumentParser, *, noun: str, advisory_help: str) -> None:
    """Define the one jury flag group every review-aware surface accepts (#1043).

    ``--jury`` / ``--no-jury`` / ``--jury-advisory`` are read by
    :func:`ship.resolve_jury` through :func:`_review_assignment`, and a surface that
    does not define them resolves the jury line of the review contract from defaults
    instead of from what the operator typed. That was the last residual asymmetry left
    by #1014/#1039: ``keel review`` had no jury flags, so its ``--verify`` report could
    require a ``jury-verdict`` that the ``keel ship --no-jury`` run which produced the PR
    was told never to produce. Defining the group once means a *new* review-aware
    subcommand cannot pick up two of the three, or spell one of them differently.

    ``noun`` and ``advisory_help`` keep each surface's existing wording — the jury is an
    "evidence" requirement to ``keel merge`` and a "gate" to ``keel ship`` — while the
    flag names, actions and defaults come from here.
    """
    parser.add_argument("--jury", action="store_true", help=f"enable {noun}")
    parser.add_argument("--no-jury", action="store_true", help=f"disable {noun}")
    parser.add_argument("--jury-advisory", action="store_true", help=advisory_help)


def _add_bench_args(parser: argparse.ArgumentParser) -> None:
    """``--effort`` and ``--team`` — the two per-run overrides that pick a bench (#1017).

    Defined once and added to the batch commands **and** to ``ship``/``plan``, because a
    batch hands these down verbatim. When only the parents accepted them, the published
    ``child_args`` named two flags the child's own parser rejected, so every propagated
    handoff died on ``unrecognized arguments`` — the promise was in the contract and the
    parser could not keep it.
    """
    parser.add_argument(
        "--effort",
        choices=delegate.EFFORTS,
        default=None,
        help="reasoning effort for the implementer seat; wins over the seat's own and "
        "over knobs.team.by_difficulty",
    )
    parser.add_argument(
        "--team",
        dest="team_profile",
        default=None,
        metavar="PROFILE",
        help="knobs.team.profiles entry that staffs this run; outranks team.by_difficulty",
    )


def _add_staffing_args(parser: argparse.ArgumentParser, *, reviewers: bool = False) -> None:
    """The staffing flags a batch runner accepts and hands to every child ship (#1017).

    One definition for every batch command, because these are propagated verbatim: a
    command that spelled ``--team`` differently would hand its children a flag the child
    does not have, and the failure would look like the child ignoring the operator.
    """
    parser.add_argument(
        "--delegate",
        default=None,
        help="per-run implementer override (provider or provider:model) for every child ship",
    )
    parser.add_argument(
        "--review-delegate",
        action="append",
        default=[],
        metavar="PROVIDER",
        help="per-run reviewer override, positional per slot; repeatable",
    )
    _add_bench_args(parser)
    if reviewers:
        parser.add_argument(
            "--reviewers",
            type=int,
            choices=(1, 2, 3),
            default=None,
            help="override the risk-derived reviewer count for every child ship",
        )


def _add_ship_parser(parser: argparse.ArgumentParser, *, command: str) -> None:
    parser.add_argument("path", help="path to project.yaml")
    parser.add_argument("--root", default=".", help="repo root for git, gates + extensions")
    parser.add_argument("--pr", type=int, default=None, help="PR number for CI status (gh)")
    parser.add_argument("--hotfix", action="store_true", help="emergency: bypass the merge window")
    parser.add_argument(
        "--dry-run", action="store_true", help="explicitly mark the assessment as non-mutating"
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help=("run the live preflight gate and fail before gates if consent is missing"),
    )
    parser.add_argument(
        "--approve-scope",
        action="append",
        default=[],
        help="approve a consent scope for this run; repeat or comma-separate",
    )
    parser.add_argument(
        "--operator",
        default=None,
        help="operator identifier to include in an approved consent record",
    )
    parser.add_argument(
        "--consent-mode",
        choices=consent.CONSENT_MODES,
        default=None,
        help="operator consent mode: explicit, standing, or agent",
    )
    parser.add_argument(
        "--target", default=None, help="task target to include in the consent prompt and record"
    )
    parser.add_argument(
        "--append-ledger",
        action="store_true",
        help="append the structured ship run record when --live succeeds",
    )
    parser.add_argument(
        "--run-id", default=None, help="operator/session run id to store in the run ledger record"
    )
    parser.add_argument(
        "--run-events-file",
        default=None,
        help="JSON run-events file to evaluate and stamp into the ledger record",
    )
    parser.add_argument(
        "--max-rounds",
        type=_positive_int,
        default=None,
        help="explicit run-control work-unit budget override",
    )
    parser.add_argument(
        "--issue",
        type=_positive_int,
        default=None,
        help="issue number to store in the run ledger record",
    )
    parser.add_argument(
        "--pull-request",
        dest="ledger_pr",
        type=_positive_int,
        default=None,
        help="PR number to store in the run ledger record without CI lookup",
    )
    parser.add_argument(
        "--branch", default=None, help="branch name to store in the run ledger record"
    )
    parser.add_argument(
        "--head-sha",
        default=None,
        help="head commit SHA to store in the run ledger record; a learning sink outside "
        "the checkout links each changed file on GitHub at it (#1166)",
    )
    parser.add_argument(
        "--declared-file",
        action="append",
        default=None,
        help="implementer's declared in-scope file path (repeatable); "
        "recorded for keel scope-verify branch-contamination checks",
    )
    parser.add_argument(
        "--capture-status",
        type=_capture_status_arg,
        default=None,
        help="capture outcome to store in the run ledger record; pass "
        f"'{CAPTURE_STATUS_NOT_RUN}' for a run that never reached "
        "capture (e.g. re-recording gates after a rebase), which "
        "records no marker and does not count as a merge",
    )
    parser.add_argument(
        "--capture-reason",
        default=None,
        help="capture outcome reason to store in the run ledger record",
    )
    parser.add_argument(
        "--capture-artifact",
        default=None,
        help="durable capture artifact reference (path or content hash) "
        "proving an applied capture; required for clean reconcile",
    )
    parser.add_argument(
        "--gate-result",
        action="append",
        default=[],
        type=_gate_result_arg,
        metavar="ID=pass|fail",
        help="record the verdict of a gate this command cannot execute "
        "(an agentic gate, run by the dispatching agent); repeatable",
    )
    parser.add_argument(
        "--implementer", default=None, help="effective implementer codename or vendor/model label"
    )
    parser.add_argument(
        "--phase-implementer",
        action="append",
        default=[],
        type=_phase_implementer_arg,
        metavar="PHASE=LABEL",
        help="effective implementer for one implement_mode: tdd phase "
        "(tests|implementation); defaults to --implementer for both; repeatable",
    )
    parser.add_argument(
        "--loop-iteration",
        action="append",
        default=[],
        type=_loop_iteration_arg,
        metavar="K=SHA:pass|fail",
        help="one s4 loop iteration to record (#1165): its 1-based number, the commit it "
        "ended with, and whether the gates passed after it; repeatable",
    )
    parser.add_argument(
        "--reviewer-agent",
        action="append",
        default=[],
        help="effective reviewer codename or vendor/model label; repeatable",
    )
    parser.add_argument(
        "--tester", default=None, help="effective tester codename or vendor/model label"
    )
    parser.add_argument(
        "--host-agent",
        default=None,
        help="host agent codename (e.g. claude/codex/agy) for the run context",
    )
    parser.add_argument(
        "--transport",
        choices=("gh", "mcp"),
        default=None,
        help="detected GitHub transport for the run context; "
        "defaults to the resolved transport when omitted",
    )
    parser.add_argument(
        "--strict-run-context",
        action="store_true",
        help="block live ledger append when required run-context fields would degrade",
    )
    parser.add_argument(
        "--issue-title",
        default=None,
        help="issue title to include in the intake/readiness contract",
    )
    parser.add_argument(
        "--issue-body",
        default=None,
        help="issue body markdown to include in the intake/readiness contract",
    )
    parser.add_argument(
        "--issue-label",
        action="append",
        default=[],
        help="issue label for intake/readiness; repeat or comma-separate",
    )
    parser.add_argument(
        "--role",
        default=None,
        help="issue role label used to resolve knobs.team.implement.by_role",
    )
    parser.add_argument(
        "--delegate",
        default=None,
        help="per-run implementer override (provider or provider:model); "
        "wins over knobs.team.implement",
    )
    parser.add_argument(
        "--review-delegate",
        action="append",
        default=[],
        metavar="PROVIDER",
        help="per-run reviewer override, positional per slot: the first flag is slot A, "
        "the second slot B; repeatable",
    )
    _add_bench_args(parser)
    parser.add_argument(
        "--review-comments",
        choices=("inline", "summary"),
        default="inline",
        help="review posting mode for the resolved ship contract",
    )
    parser.add_argument(
        "--reviewers",
        type=int,
        choices=(1, 2, 3),
        default=None,
        help="override the risk-derived reviewer count",
    )
    _add_jury_flags(
        parser,
        noun="the cross-vendor jury gate",
        advisory_help="make an enabled jury advisory instead of merge-gating",
    )
    parser.add_argument(
        "--profile",
        choices=("standard", "compound"),
        default="standard",
        help="workflow profile: standard (default) or compound",
    )
    parser.add_argument(
        "--compound",
        action="store_true",
        help="select the compound workflow profile (alias for --profile compound)",
    )
    parser.add_argument(
        "--tdd",
        action="store_true",
        help=_TDD_FLAG_HELP,
    )
    parser.add_argument(
        "--loop",
        action="store_true",
        help=_LOOP_FLAG_HELP,
    )
    # `keel loop brief` has always taken an explicit budget; ship had no counterpart, so a
    # run that looped four times under `--max-iterations 4` was refused at s11 — "iteration
    # 4 exceeds the budget of 3" — against a policy it never used, after the work was done
    # (#1173). Same bound as `loop brief`'s, so one budget cannot be legal to run and
    # illegal to record.
    parser.add_argument(
        "--max-iterations",
        type=_bounded_int(loop.MIN_ITERATIONS, loop.MAX_ITERATIONS_LIMIT),
        default=None,
        help="explicit loop budget for this run (1..10), recorded as its source; "
        "without it knobs.loop and --loop are the policy",
    )
    _add_wizard_arguments(parser)
    parser.add_argument("--json", action="store_true", help="emit structured JSON")
    parser.set_defaults(func=_cmd_ship, ship_command=command)


def _add_wizard_arguments(parser: argparse.ArgumentParser) -> None:
    """The `--wizard` pair every command with a provider picker shares (#1018)."""
    parser.add_argument(
        "--wizard",
        action="store_true",
        help="interactive pre-s1 picker for implementer/gate/reviewer seats, built "
        "from the `keel doctor --providers` probe; a logged no-op with no terminal",
    )
    parser.add_argument(
        "--wizard-answer",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="pre-answer one wizard question without prompting (repeatable, or "
        "semicolon-separated); makes a wizard run reproducible and offline",
    )


def _issue_scope_override(value: str) -> tuple[int, tuple[str, ...]]:
    """``--issue-scope N=glob[,glob…]`` (#1274), validated by the pure parser."""
    try:
        return swarm.parse_issue_scope_override(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _add_issue_scope_arg(parser: argparse.ArgumentParser) -> None:
    """The per-issue scope override every swarm planning command takes."""
    parser.add_argument(
        "--issue-scope",
        action="append",
        type=_issue_scope_override,
        default=[],
        metavar="N=GLOB[,GLOB...]",
        help=(
            "issue N touches these path globs; wins over the issue's own Scope: line and "
            "area: labels. Repeat per issue"
        ),
    )


def _positive_int(value: str) -> int:
    parsed = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def _bounded_int(low: int, high: int | None = None):
    """An argparse type holding a flag to the bounds the schema holds the knob to."""

    def integer(value: str) -> int:
        parsed = int(value)
        if parsed < low or (high is not None and parsed > high):
            bounds = f"{low}..{high}" if high is not None else f"at least {low}"
            raise argparse.ArgumentTypeError(f"must be an integer in {bounds}")
        return parsed

    return integer


def _nonnegative_int(value: str) -> int:
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be a non-negative integer")
    return parsed


def _parse_pr_issue_mapping(value: str) -> tuple[int, int]:
    if "=" not in value:
        raise argparse.ArgumentTypeError("linked issue mapping must be PR=ISSUE")
    raw_pr, raw_issue = value.split("=", 1)
    try:
        pr = _positive_int(raw_pr)
        issue = _positive_int(raw_issue)
    except (argparse.ArgumentTypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError("linked issue mapping must be PR=ISSUE") from exc
    return pr, issue


def _today() -> str:
    """Today's UTC date, as the sink's `{date}` placeholder and frontmatter field.

    Here rather than in `capture`: the pure core takes no wall clock, so the date is
    read at the one edge that is allowed to and passed in.
    """
    import datetime

    return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%d")


def _retrieve_learnings(args, config, changed_files) -> dict:
    """Read this project's learning directories and rank them against this task.

    The I/O half of #1155, here rather than in `capture` for the same reason
    `_write_learning_sink` is: `capture.retrieve_relevant_learnings` reads a
    directory, everything that *decides* anything is pure beside it, and `assess`
    takes the result as an argument the way it takes `jury_availability`.

    Always returns a block, even when there is nothing to retrieve. A project with
    no learnings gets empty `hits` and an empty `section`, and an empty section is
    what the briefs render nothing from — so a directory that is missing, empty or
    unreadable costs a `Path.is_dir()` and changes no brief.
    """
    labels = _issue_labels(args)
    # **Declared files first, and they are the point.** Retrieval runs at s3, before
    # s4 has written a line, so the diff is empty on exactly the run that most needs
    # a lesson. `--declared-file` is what the run *states* it will touch, which is
    # the only file list that exists that early; the read diff joins it for a
    # re-run on an implemented branch. Not deduped either: the query is tokenised
    # into a set and the path match is a set intersection, so a file named twice is
    # a file named once.
    # Commands without a declared scope still retrieve by title and labels.
    changed = [*(getattr(args, "declared_file", None) or ()), *(changed_files or ())]
    sources = capture.learning_source_dirs(
        config,
        values={
            "owner": config.owner or "",
            "repo": config.repo or "",
            "base_branch": config.base_branch or "",
        },
    )
    query = capture.learning_query_text(
        title=args.issue_title,
        labels=labels,
        changed_files=changed,
    )
    hits: list[dict] = []
    for source in sources:
        # Relative to `--root`, through the same resolver the sink writes with: the
        # default `.keel/learning` otherwise reads wherever keel was launched from,
        # which on a CI runner is not the repository.
        hits.extend(
            capture.retrieve_relevant_learnings(
                query,
                _resolve_under_root(source, args.root),
                max_results=capture.DEFAULT_LEARNING_RETRIEVAL_LIMIT,
                labels=labels,
                changed_files=changed,
            )
        )
    # Re-rank across directories: each one returned its own top-k, and a shared
    # folder's best lesson must be able to outrank a repo-local weak one.
    # The same key `retrieve_relevant_learnings` sorts by, including `declared`:
    # re-sorting on the score alone here undid the rule that an exact declaration
    # outranks any amount of prose, for every project that reads two directories.
    hits.sort(key=lambda hit: (-hit["declared"], -hit["score"], hit["file"]))
    return capture.learning_retrieval_as_dict(
        sources=[str(source) for source in sources],
        hits=capture.dedupe_learning_hits(hits)[: capture.DEFAULT_LEARNING_RETRIEVAL_LIMIT],
    )


def _capture_changed_files(args, config, changed_files) -> list[str]:
    """The files this capture is about.

    **The local diff is empty on the path that matters.** s11 runs after s10 has
    squash-merged, so `--root .` is the primary checkout sitting on `base_branch`
    and `git diff --name-only main...HEAD` reports nothing — measured. The document
    then records `changed_files: []` and, worse, `learning_fingerprint` hashes an
    empty file list, so the field the sink filename exists to distinguish two
    lessons by stops distinguishing anything.

    `--pull-request` names the PR whose files those were, so they are read from the
    host when the local diff has none. Fail-soft, like the issue facts beside it:
    offline, the empty list stands and the lesson is scored on its title alone.

    Either list is then read without the sink's own documents
    (:func:`keel.capture.lesson_changed_files`): once a lesson has landed on the pull
    request, the host lists it among that pull request's files, and the document written
    before the landing and the record appended after the merge must hash the same list.
    """
    local = list(changed_files or ())
    # `args.ledger_pr or args.pr`, the same pair the sink resolves its `{pr}` from:
    # `--pull-request` lands on `ledger_pr`, and reading only `args.pr` asked the
    # host about nothing on the very command this exists for.
    pr = getattr(args, "ledger_pr", None) or getattr(args, "pr", None)
    if not local and pr is not None:
        local = github.pr_files(pr, cwd=args.root) or []
    return capture.lesson_changed_files(
        config, local, pr_number=pr, base_branch=config.base_branch or ""
    )


def _capture_issue_facts(args) -> tuple[str, str, tuple[str, ...]]:
    """The issue's title, body and labels for the learning document.

    **The adapter's s11 command does not pass them.** `--issue-title` and
    `--issue-body` are `keel plan` flags at the start of a run; the ship that
    records capture is `keel ship … --live --append-ledger --issue <N>
    --pull-request <PR> --capture-status applied`, and a later invocation inherits
    nothing. Measured on exactly that command: one file titled `Learning`, an empty
    description, a `learning` slug and `_Not recorded._` under every heading — the
    empty-document failure this feature was already once burned on, on the only path
    keel dogfoods.

    So when `--issue` names one and the flags are empty, the facts are read from the
    host. Fail-soft, like :func:`_gather_issue_facts`, which does the same for the
    blocker gate: offline, the flags stand and the document says what it can.
    """
    title = args.issue_title or ""
    body = args.issue_body or ""
    labels = _issue_labels(args)
    issue = getattr(args, "issue", None)
    if issue is None or (title and body and labels):
        return title, body, labels
    result = github.issue_facts(issue, cwd=args.root, fields="title,body,labels")
    if not result.ok:
        return title, body, labels
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        return title, body, labels
    if not isinstance(data, dict):
        return title, body, labels
    if not title and isinstance(data.get("title"), str):
        title = data["title"]
    if not body and isinstance(data.get("body"), str):
        body = data["body"]
    if not labels and isinstance(data.get("labels"), list):
        labels = tuple(
            str(item["name"])
            for item in data["labels"]
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        )
    return title, body, labels


def _gate_word(outcome) -> str:
    """What a gate outcome says in a learning document."""
    if outcome.skipped:
        return "skipped"
    if outcome.not_run:
        return "not run"
    return "ok" if outcome.ok else "failed"


def _learning_sections(args, outcomes, body: str) -> tuple[str, str, str, str]:
    """The document's prose: description, and the three contracted sections.

    Built from what the run already carries — the issue body and the gate outcomes
    — rather than from a model. The extension "fills them from the run ledger and
    the closure summary; it does not call any model itself", and a document whose
    three sections all read `_Not recorded._` is a file with a filename and nothing
    else in it.
    """
    body = (body or "").strip()
    # **Not the first line — the first line that says something.** A keel issue opens
    # with `## Deliverable` or `## Problem`, so the first non-empty line is a heading,
    # and the front matter carried it as the lesson's one-line summary. The reader
    # already skips headings when it falls back to the body; the writer was feeding
    # one through the field that bypasses that.
    description = next(
        (
            line.strip()[:200]
            for line in body.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ),
        "",
    )
    files = ", ".join(sorted(changed)) if (changed := list(args.declared_file or ())) else ""
    what_changed = body or "_Not recorded._"
    if files:
        what_changed = f"{what_changed}\n\nDeclared files: {files}"
    # `not_run` before `ok`: an agentic gate reaches the command runner as
    # `ok=True, not_run=True` so a soft gate does not spuriously fail the run, and
    # a document that recorded it as `ok` would teach the next run that a gate
    # nobody executed had passed — inside the artifact that makes `applied`
    # provable. `gates.record_gates_passed` refuses exactly this certification.
    gates = [f"{outcome.gate}: {_gate_word(outcome)}" for outcome in outcomes or ()]
    what_we_learned = "Gates on the merged head — " + (", ".join(gates) if gates else "none run")
    do_differently = (
        "Recorded automatically from the run. Edit this file to say what the next "
        "run should do differently; the read path scores on its text."
    )
    return description, what_changed, what_we_learned, do_differently


def _write_learning_sink(
    args,
    config,
    changed_files,
    existing_records,
    outcomes,
    facts,
    *,
    head_sha: str | None = None,
) -> dict | None:
    """Write this run's learning document, or `None` when there is nothing to write.

    The plan is pure (:func:`keel.capture.learning_sink_plan`); this is the thin I/O
    around it, which is why it lives here and not in `capture`. It returns
    ``{"ok": bool, "path": str | None, "error": str | None, "reused": bool}`` so the
    caller can decide what the record says — a writer that reached into the record
    itself would put policy in the I/O layer.

    ``reused`` marks the one result that wrote nothing: a `duplicate` decision, whose
    artifact is the file the run it duplicates already wrote (see
    :func:`_duplicate_learning_artifact`).

    Fail-soft by contract: any `OSError` becomes ``ok: False`` and the caller
    downgrades the capture to ``skipped:capability-unavailable``. A capture that
    could not be written must not fail a merge that already happened.
    """
    # A dry run must write nothing. And neither must a run that will record
    # nothing: the artifact exists to be *named by a ledger record*, so writing one
    # without `--append-ledger` leaves the same orphan in a knowledge folder that
    # asking the clash first was added to prevent — reachable by dropping one flag
    # the adapter happens to pass.
    if not (args.live and args.append_ledger):
        return None
    # **Redact the values, then render.** Sanitizing the finished document put the
    # replacement *inside* a front-matter scalar the quoter had already decided was
    # safe: `ghp_AAA…` is plain YAML (letters, digits, underscore), so it went in
    # bare, and `[REDACTED:github-token]` in its place makes a real parser read a
    # list where a title should be. A redacted value is quoted like any other value
    # when it goes through `_yaml_scalar` — and the filename, built from the title,
    # stops carrying most of the token through `_slugify`.
    status = _resolved_capture_status(args.capture_status)
    title, body, labels = facts
    decision = capture.learning_decision(
        # The *unredacted* title and labels, and the same ones the ledger's own
        # `record_marker` is given: this is the dedupe fingerprint, and a sink that
        # fingerprinted the host's title while the record fingerprinted an empty flag
        # would dedupe against a value nothing else computes.
        title=title,
        labels=labels,
        changed_files=changed_files or (),
        capture_status=status,
        capture_reason=args.capture_reason,
        # The records the dedupe needs. Without them `learning_decision` can
        # never answer `duplicate`, so the skip this feature documents was
        # unreachable on the only path that writes.
        existing_records=existing_records or (),
        config=config,
    )
    # Asked before anything expensive happens. Reading the redaction policy on a run
    # that writes nothing raised an invalid `capture_redaction` pattern from here,
    # past the handler `_cmd_ship` has for exactly that failure.
    if not capture.learning_sink_writes(config=config, decision=decision, capture_status=status):
        return _duplicate_learning_artifact(config, decision, status, existing_records, args.root)
    # **Redact the values, then render.** Sanitizing the finished document put the
    # replacement *inside* a front-matter scalar the quoter had already decided was
    # safe: `ghp_AAA…` is plain YAML (letters, digits, underscore), so it went in
    # bare, and `[REDACTED:github-token]` in its place makes a real parser read a
    # list where a title should be. A redacted value is quoted like any other when
    # it goes through `_yaml_scalar` — and the filename, built from the title, stops
    # carrying most of the token through `_slugify`.
    try:
        policy = redaction.policy_from_config(config)
    except redaction.RedactionError as exc:
        # Fail-soft, like an unwritable directory: an invalid `capture_redaction`
        # pattern must not kill a run whose merge already happened. `_cmd_ship`
        # reports the policy properly when the *ledger* is sanitized; raising from
        # here reached no handler at all and ended the command in a traceback.
        return {"ok": False, "path": None, "error": str(exc), "reused": False}
    fields = redaction.sanitize(
        {
            # **Every value the document is rendered from**, not the ones a secret
            # is most likely to be in. A `changed_files` path or a label that *is* a
            # token — `ghp_…` and nothing else — is plain YAML, so it went in bare
            # and the document pass put the replacement inside it: the same break as
            # the title, one field over, twice. This is the whole set.
            "title": title,
            "labels": labels,
            "changed_files": changed_files or (),
            "sections": _learning_sections(args, outcomes, body),
        },
        policy,
    ).value
    description, what_changed, what_we_learned, do_differently = fields["sections"]
    # Not `None` by construction: `learning_sink_writes` above is the same gate this
    # consults, which is why it exists as its own function.
    plan = capture.learning_sink_plan(
        config=config,
        decision=decision,
        capture_status=status,
        owner=config.owner,
        repo=config.repo,
        base_branch=config.base_branch,
        date=_today(),
        pr_number=args.ledger_pr or args.pr,
        title=fields["title"],
        issue_number=args.issue,
        labels=fields["labels"],
        changed_files=fields["changed_files"],
        description=description,
        what_changed=what_changed,
        what_we_learned=what_we_learned,
        do_differently=do_differently,
        # The **Files** section links each path on GitHub at this head when the
        # sink is outside the checkout (#1166); an in-repo sink links relatively
        # and never reads it.
        head_sha=args.head_sha if head_sha is None else head_sha,
    )
    # **Absolute, so the recorded path means one thing.** `--root` is whatever the
    # operator typed: `.`, an absolute path, or a relative `repo`. Recording the
    # joined-but-still-relative result made the artifact mean "relative to the
    # directory that run happened to be launched from", and reading it back through
    # the same join then prefixed the root twice (`repo/repo/learnings/…`), found
    # nothing, and recorded `applied` with no artifact — the finding this whole
    # reuse exists to close.
    directory = _resolve_under_root(plan["directory"], args.root)
    # Anchored somewhere this host cannot write: `C:/knowledge` is a *relative* path
    # to POSIX, so resolving it here would put a `C:` directory next to whatever the
    # process happened to be standing in. Fail-soft, as an unwritable directory does
    # — the machine, not the config, is what cannot honour it.
    #
    # `pragma: no cover` on the branch, not the body, and for a measured reason: a
    # path anchored on *another* platform is what triggers this, and on the Windows
    # legs a rooted path is native too, so the condition cannot be made true there.
    # The ubuntu and macos legs cover it through
    # `test_a_sink_this_platform_cannot_write_fails_soft`, and
    # `learning_sink_in_worktree`'s pure test pins both anchors on every platform.
    if (  # pragma: no cover - only reachable where a foreign anchor is not a native one
        workspace.is_root_anchored(plan["directory"]) and not directory.is_absolute()
    ):
        return {
            "ok": False,
            "path": None,
            "error": f"sink path {plan['directory']!r} is not writable on this platform",
            "reused": False,
        }
    target = directory / plan["filename"]
    # A second pass over the finished document. Redaction before durability is the
    # capture contract's own rule — `contract_as_dict` declares
    # `durable_artifacts.requires_redaction` and the ledger sanitizes every record
    # it writes — and this catches anything the renderer itself carried in. A no-op
    # on values already sanitized above.
    result = redaction.sanitize(plan["content"], policy)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        workspace.write_text_atomic(target, result.value)
    except OSError as exc:
        return {"ok": False, "path": None, "error": str(exc), "reused": False}
    return {
        "ok": True,
        "path": _recordable_artifact(target, args.root),
        "error": None,
        "reused": False,
    }


def _duplicate_learning_artifact(
    config, decision, capture_status, existing_records, root
) -> dict | None:
    """Point a deduped run at the file the run it duplicates already wrote.

    The path is only claimed when it is still there. A record can name a file
    that has since been deleted, or one written on another machine into a shared
    knowledge folder this checkout cannot see, and an `artifact` that resolves to
    nothing is a worse answer than no artifact at all: `capture-verify` would
    report a clean session while the proof it names does not exist.

    This is where the `machine` scope is *acted on*, and deliberately not in
    `capture.duplicate_learning_artifact` (#1185). Dropping such a path in the pure
    layer looks right and is not: on the host that wrote the file it is readable, and
    refusing it there records `applied` with no artifact — the finding this reuse
    exists to prevent, raised on the one machine where the artifact is real.
    """
    recorded = capture.duplicate_learning_artifact(
        config=config,
        decision=decision,
        capture_status=capture_status,
        existing_records=existing_records or (),
    )
    if recorded is None:
        return None
    if _recorded_artifact(recorded, root) is None:
        return None
    return {"ok": True, "path": recorded, "error": None, "reused": True}


def _recordable_artifact(target: Path, root: str) -> str:
    """The artifact path to store: **relative to `--root` when it is inside it.**

    Neither obvious answer survives alone, and both were shipped. The join of
    whatever `--root` happened to be meant "relative to the directory *that* run
    was launched from", so a relative `--root repo` prefixed the root twice reading
    its own file back. Made absolute instead, it named a filesystem location — and
    the file is *committed*, so the next worktree (s2 cuts it from
    `origin/<base_branch>`) and every CI runner hold the same lesson at a different
    absolute path, where the duplicate reuse could no longer find it.

    A path inside the checkout is recorded the way the repository names it and
    resolves against whatever root reads it later; one outside — a shared knowledge
    folder — stays absolute, because nothing else can name it.
    """
    # Normalised on both sides: `Path(".").absolute()` keeps the `.` component, so
    # `--root .` — the default, and the shape the adapter uses — never matched its
    # own root and every record came out absolute again.
    absolute = Path(os.path.normpath(target.absolute()))
    base = Path(os.path.normpath(Path(root).absolute()))
    try:
        # **`as_posix()`, not `str()`.** A relative record is written on one
        # machine and read on another — that is the whole reason it is relative —
        # and `str(PurePath)` gives `\` on Windows, which a POSIX reader takes as
        # one filename rather than three components. The tree already uses
        # `as_posix()` for exactly this in `install.py`.
        return absolute.relative_to(base).as_posix()
    except ValueError:
        return str(absolute)


def _recorded_artifact(recorded: str, root: str) -> Path | None:
    """The recorded artifact on this machine, or `None` when it is not there."""
    path = _resolve_under_root(recorded, root)
    return path if path.is_file() else None


def _resolve_under_root(recorded: str, root: str) -> Path:
    """Where a recorded artifact path actually is on this machine.

    The same rule the write path applies, and it has to be: `--root` defaults to
    `.`, so a live run from the repository records a **relative**
    `.keel/learning/…md`. Resolved against the process directory instead, a later
    run launched from anywhere else — a CI runner, a worktree, a cron shell — would
    find nothing and record `applied` with no artifact, which is the finding this
    reuse exists to prevent.
    """
    # `workspace.is_root_anchored`, not this host's `is_absolute()`: the predicate
    # that decides whether the sink is in-repo already asks it that way, and the
    # writer asking differently is the two halves of one question disagreeing —
    # `C:/knowledge/learnings` was joined under the root on macOS, producing a `C:`
    # directory *inside* the working tree that the adapter is told not to commit.
    path = Path(recorded).expanduser()
    return path if workspace.is_root_anchored(str(path)) else Path(root) / path


def _resolved_capture_status(value: str | None) -> str | None:
    """The capture status to store, resolving the not-run sentinel to ``None``.

    ``None`` is the ledger's existing representation of "this record makes no
    capture claim" — :func:`keel.capture.record_marker` already returns a block
    with ``marker: None`` for it. See :data:`CAPTURE_STATUS_NOT_RUN` for why the
    sentinel is resolved here rather than added to ``capture.STATUSES``.
    """
    return None if value == CAPTURE_STATUS_NOT_RUN else value


def _capture_status_arg(value: str) -> str:
    if value in (CAPTURE_STATUS_NOT_RUN, "skipped"):
        return value
    try:
        capture.normalize_status(value)
    except capture.CaptureError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    return value


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    func = getattr(args, "func", None)
    if func is None:
        parser.print_help()
        return 2
    try:
        return func(args)
    except ledger.LedgerError as exc:
        print(f"invalid ledger path: {exc}", file=sys.stderr)
        return 1
    except checkpoint.CheckpointError as exc:
        print(f"invalid checkpoint path: {exc}", file=sys.stderr)
        return 1
    except juryavail.JuryUnavailableError as exc:
        # `knobs.team.jury.on_unavailable: block` and the panel cannot be staffed here
        # (#1066). Raised at the probe — the only place the measurement is taken — and
        # caught once here, so every review-aware surface refuses identically. Six
        # near-copies of the same check would drift, and a surface that missed it would
        # review a jury tier with a bench the project's policy refused.
        print(str(exc), file=sys.stderr)
        return 1
