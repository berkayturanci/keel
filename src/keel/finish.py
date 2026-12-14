"""``keel finish`` decision logic — pure.

``keel finish`` chains steps keel already has (``review``, the CI wait, ``ship`` and
``merge``); it adds no new refusal and removes none. This module holds only the part that is
a *decision* — which steps run, what a CI snapshot means for the wait, how the timeout is
accounted — so it can be tested without a clock, a network or a subprocess. The I/O (the
polling loop, the ``gh`` calls, the sub-command invocations) is in :mod:`keel.cli`.

Two properties are deliberate:

* **A timeout is a timeout.** :func:`ci_decision` answers ``timeout`` once the elapsed time
  reaches the budget while checks are still pending; nothing here turns it into ``proceed``.
* **No bypass.** The argv builders never emit ``--hotfix``, ``--no-checkpoint-gate`` or
  ``--operator-override``; the steps run with exactly the refusals they have on their own.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime

from . import consent, evidence

SCHEMA_VERSION = "keel.finish.v1"

STEP_REVIEW = "review"
STEP_CI = "ci"
STEP_WINDOW = "window"
STEP_SHIP = "ship"
STEP_MERGE = "merge"

ACTION_PROCEED = "proceed"
ACTION_WAIT = "wait"
ACTION_RERUN = "rerun"
ACTION_FAILED = "failed"
ACTION_TIMEOUT = "timeout"

#: The job check and the check-run it publishes. A failure of either that completed
#: before the newest verdict comment is the push-time run, not a verdict on the
#: evidence (#1591). They share one Actions run: the job rewrites the check-run.
EVIDENCE_VERIFY_CHECK = "keel evidence (verify)"
EVIDENCE_REQUIRED_CHECK = "keel evidence (required)"
EVIDENCE_CHECK_NAMES = frozenset({EVIDENCE_VERIFY_CHECK, EVIDENCE_REQUIRED_CHECK})
_VERDICT_MARKERS = frozenset({evidence.REVIEW_VERDICT_MARKER, evidence.JURY_VERDICT_MARKER})

#: Consecutive unreadable CI snapshots tolerated before the wait gives up. One dropped
#: request during a thirty-minute wait must not end it; a host that cannot be read at all
#: must not be waited on for the whole budget either.
MAX_READ_FAILURES = 3

_STEP_DESCRIPTIONS = {
    STEP_REVIEW: "post the supplied review verdicts (keel review --live)",
    STEP_CI: "wait for CI on the head, bounded by --ci-timeout",
    STEP_WINDOW: "stop if the merge window is closed (no bypass)",
    STEP_SHIP: "record the gates-pass ledger entry (keel ship --live --append-ledger)",
    STEP_MERGE: "merge through the evidence gate (keel merge)",
}


def plan_steps(*, reviews: bool, rerun: Sequence[str] = ()) -> list[dict[str, object]]:
    """The ordered steps of one finish, each ``{name, description}``.

    ``review`` is present only when reviews were supplied. Reviews go first so they are
    posted while CI is still running rather than after it.
    """
    names = [STEP_REVIEW] if reviews else []
    names += [STEP_CI, STEP_WINDOW, STEP_SHIP, STEP_MERGE]
    steps: list[dict[str, object]] = []
    for name in names:
        step: dict[str, object] = {
            "name": name,
            "step": name,
            "description": _STEP_DESCRIPTIONS[name],
        }
        if name == STEP_CI and rerun:
            step["rerun_flaky"] = list(rerun)
        steps.append(step)
    return steps


def next_sleep(interval: float, timeout: float, elapsed: float) -> float:
    """How long to sleep before the next poll: the interval, never past the deadline."""
    return max(0.0, min(interval, timeout - elapsed))


def poll_cap(timeout: float, interval: float) -> int:
    """An upper bound on polls, independent of the clock.

    The wait loop is bounded by elapsed time, and *also* by this count, so a clock that
    does not advance (a stubbed one, a suspended machine) cannot make it spin forever.
    """
    return math.ceil(timeout / interval) + 3


def read_failures_exhausted(consecutive: int) -> bool:
    return consecutive >= MAX_READ_FAILURES


def _names(value: object) -> list[str]:
    return [str(n) for n in value] if isinstance(value, list) else []


def _comparable_time(value: object) -> datetime | None:
    """A timezone-aware GitHub timestamp, or ``None`` when it cannot be ordered.

    Naive timestamps are refused: they are not comparable with the UTC stamps the
    API returns, and treating one as earlier would reclassify a real failure.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def newest_verdict_at(comments: object) -> datetime | None:
    """``created_at`` of the latest trusted review or jury verdict comment, or ``None``.

    The header marker is what makes a comment a verdict; a mention further down is
    prose. ``created_at`` does not move when the comment is edited, which is the
    same clock the evidence gate uses for "this comment's time". Trust is the same
    rule as :func:`keel.evidence._is_trusted_source`: an untrusted comment, or one
    that omits ``author_association``, cannot move the clock.
    """
    if not isinstance(comments, list):
        return None
    latest: datetime | None = None
    for item in comments:
        if not isinstance(item, dict):
            continue
        if not evidence._is_trusted_source(item):
            continue
        when = _comparable_time(item.get("created_at"))
        body = item.get("body")
        if when is None or not isinstance(body, str):
            continue
        if evidence.marker_in_header(body) not in _VERDICT_MARKERS:
            continue
        if latest is None or when > latest:
            latest = when
    return latest


def stale_evidence_names(ci: object, verdict_at: datetime | None) -> list[str]:
    """Evidence checks whose latest failure completed strictly before ``verdict_at``.

    Missing, unparsable, naive, or equal-or-later completion is not stale. A naive
    ``verdict_at`` is not comparable with the UTC stamps the API returns, so it is
    not stale either. A real failure — one that ran after the verdicts — must not
    be handed to the rerun allowlist.
    """
    if (
        not isinstance(verdict_at, datetime)
        or verdict_at.tzinfo is None
        or not isinstance(ci, dict)
    ):
        return []
    completed_at = ci.get("check_completed_at")
    if not isinstance(completed_at, Mapping):
        return []
    stale: list[str] = []
    for name in _names(ci.get("failing_checks")):
        if name not in EVIDENCE_CHECK_NAMES:
            continue
        done = _comparable_time(completed_at.get(name))
        if done is not None and done < verdict_at:
            stale.append(name)
    return stale


def evidence_rerequest_reason(summary: str, run_ids: Sequence[str], repo: str | None) -> str:
    """``summary`` plus the one re-request, with a link when the repo is known."""
    links: list[str] = []
    for run_id in dict.fromkeys(run_ids):
        if repo:
            links.append(f"https://github.com/{repo}/actions/runs/{run_id}")
        else:
            links.append(f"run {run_id}")
    return f"{summary}; re-requested once; still failing: {', '.join(links)}"


def ci_decision(
    ci: object,
    *,
    elapsed: float,
    timeout: float,
    rerun: Sequence[str] = (),
    reran: Sequence[str] = (),
    settling: Sequence[str] = (),
    settle: float = 0,
) -> dict[str, object]:
    """What one CI snapshot means for the wait: ``{action, names}``.

    ``ci`` is the rollup state :func:`keel.cli._ci_rollup_state` returns. ``rerun`` names the
    checks the operator allowed to be rerun once, ``reran`` those already rerun, and
    ``settling`` those rerun within the settle window: GitHub can keep showing the old
    failure for a while after a rerun is requested, and that stale failure must be waited out
    rather than read as the rerun failing. ``settle`` is the grace, in seconds, an empty
    rollup is waited on before it is accepted as "no checks".
    """
    ci = ci if isinstance(ci, dict) else {}
    state = ci.get("state")
    if state == "pass":
        return {"action": ACTION_PROCEED, "names": []}
    if state == "no-checks":
        # Right after a push the rollup is empty until the workflows register, which is when
        # finish is usually run. An empty set is waited on for `settle` seconds (never past
        # the timeout) before it is taken as a genuinely check-less pull request; whether
        # that is acceptable (docs-only) is then the merge gate's call, not the wait's.
        if elapsed < settle and elapsed < timeout:
            return {"action": ACTION_WAIT, "names": []}
        return {"action": ACTION_PROCEED, "names": []}
    if state == "fail":
        failing = _names(ci.get("failing_checks"))
        if not failing:
            # A failing state that names nothing is still a failure, not a wait.
            return {"action": ACTION_FAILED, "names": []}
        real = [n for n in failing if n not in settling]
        if not real:
            return _wait_or_timeout(failing, elapsed, timeout)
        allowed = [n for n in real if n in rerun and n not in reran]
        if len(allowed) == len(real):
            pending = _names(ci.get("pending_checks"))
            if pending:
                # `gh run rerun --failed` is refused while the run still has jobs in
                # flight, and the snapshot does not say which run a pending check is in.
                # So the rerun waits until nothing is pending (within the budget).
                return _wait_or_timeout(pending, elapsed, timeout)
            return {"action": ACTION_RERUN, "names": allowed}
        return {"action": ACTION_FAILED, "names": real}
    return _wait_or_timeout(_names(ci.get("pending_checks")), elapsed, timeout)


def _wait_or_timeout(names: list[str], elapsed: float, timeout: float) -> dict[str, object]:
    if elapsed >= timeout:
        return {"action": ACTION_TIMEOUT, "names": names}
    return {"action": ACTION_WAIT, "names": names}


def consent_argv(
    approve_scope: Sequence[str], operator: str | None, consent_mode: str | None
) -> list[str]:
    """The consent flags every step is given, so one approval covers the whole finish."""
    argv: list[str] = []
    for scope in approve_scope:
        argv += ["--approve-scope", scope]
    if operator:
        argv += ["--operator", operator]
    if consent_mode:
        argv += ["--consent-mode", consent_mode]
    return argv


def review_argv(
    *,
    path: str,
    root: str,
    pr: int,
    issue: int | None,
    reviews: str,
    closure: str | None,
    consent: Sequence[str],
) -> list[str]:
    argv = ["review", path, "--root", root, "--pr", str(pr), "--reviews", reviews, "--live"]
    if issue is not None:
        argv += ["--issue", str(issue)]
    if closure:
        argv += ["--closure", closure]
    return argv + list(consent)


def ship_argv(
    *,
    path: str,
    root: str,
    pr: int,
    issue: int,
    branch: str | None = None,
    head_sha: str | None = None,
    run_id: str | None,
    capture_status: str | None,
    capture_reason: str | None,
    capture_artifact: str | None,
    implementer: str | None,
    consent: Sequence[str],
) -> list[str]:
    argv = ["ship", path, "--root", root, "--pr", str(pr), "--issue", str(issue)]
    argv += ["--live", "--append-ledger"]
    for flag, value in (
        ("--branch", branch),
        ("--head-sha", head_sha),
        ("--run-id", run_id),
        ("--capture-status", capture_status),
        ("--capture-reason", capture_reason),
        ("--capture-artifact", capture_artifact),
        ("--implementer", implementer),
    ):
        if value:
            argv += [flag, value]
    return argv + list(consent)


def merge_argv(
    *,
    path: str,
    root: str,
    pr: int,
    issue: int,
    method: str,
    transport: str,
    run_id: str | None,
    consent: Sequence[str],
) -> list[str]:
    argv = ["merge", path, "--root", root, "--pr", str(pr), "--issue", str(issue)]
    argv += ["--method", method, "--transport", transport]
    if run_id:
        argv += ["--run-id", run_id]
    return argv + list(consent)


def _nested(mapping: object, *keys: str) -> Mapping[str, object] | None:
    current: object = mapping
    for key in keys:
        if not isinstance(current, Mapping):
            return None
        current = current.get(key)
    return current if isinstance(current, Mapping) else None


def _nonempty_str(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _extract_refusal_detail(result: Mapping[str, object]) -> str | None:
    """Extract the blocking cause from a refused subcommand result.

    Prefers structured refusal fields in ``output`` over ``stderr``, because a subcommand
    can emit an advisory warning on ``stderr`` (such as a missing ``model:<base>`` label)
    before failing later on a blocking gate or consent check.
    """
    output = result.get("output")
    if isinstance(output, Mapping):
        for key in ("error", "reason"):
            if text := _nonempty_str(output.get(key)):
                return text
        if op_consent := _nested(output, "contract", "operator_consent"):
            if consent_reason := consent.missing_consent_reason(op_consent):
                return consent_reason
        if controls := _nested(output, "result", "run_ledger", "record", "run_controls"):
            if controls.get("hard_halt"):
                halt_reason = _nonempty_str((_nested(controls, "reason") or {}).get("reason"))
                return (
                    f"run controls halted: {halt_reason}" if halt_reason else "run controls halted"
                )
        if merge := _nested(output, "result", "assessment", "merge"):
            if merge.get("action") == "block":
                if merge_reason := _nonempty_str(merge.get("reason")):
                    return merge_reason
    stderr_lines = [
        line.strip() for line in str(result.get("stderr", "")).splitlines() if line.strip()
    ]
    if stderr_lines:
        return stderr_lines[-1]
    return None


def step_refusal_reason(command: str, result: Mapping[str, object]) -> str:
    """Format the refusal reason for a non-zero subcommand step."""
    base = f"keel {command} refused (exit {result.get('exit_code')})"
    detail = _extract_refusal_detail(result)
    return f"{base}: {detail}" if detail else base
