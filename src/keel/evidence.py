"""Deterministic pre-merge evidence verification.

The ship adapter is agentic, but the artifacts it must leave behind are not:
reviewer verdict comments/reviews, the jury verdict a gating jury requires, and the stable
closure comment marker. This module keeps the check pure so CI can enforce it
without trusting prose in an agent prompt.

Classification is **header-anchored**: :func:`marker_in_header` decides what a
comment is from its first non-empty line and nothing else, so a marker a reviewer
quotes in prose is content rather than a classification signal (#1026). The ship
assessment heading is anchored the same way, from its own header line (#1035).
"""

from __future__ import annotations

import hashlib
import re
import shlex
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Any

from . import agents, closure, juryavail
from . import team as team_policy

SCHEMA_VERSION = "keel.evidence.v1"
#: ``reviewers.panel`` when the cross-vendor jury *is* the review for this tier
#: (``knobs.team``'s ``review.by_tier.<n>: jury``), and the minimum distinct
#: vendors such a panel must span. Both come from :mod:`keel.team`, the leaf
#: module that owns the team vocabulary, so the gate and the policy cannot drift.
JURY_PANEL = team_policy.JURY_PANEL
DEFAULT_MINIMUM_JURY_VENDORS = team_policy.DEFAULT_MIN_VENDORS
AGENT_LABEL_PREFIX = "agent:"
MODEL_LABEL_PREFIX = "model:"
REVIEW_VERDICT_MARKER = "keel.review-verdict.v1"
#: The ``Verdict:`` tokens that **approve** a change (#1426). A review verdict counts
#: toward ``review-verdict-N`` only when the first word of its ``Verdict:`` line is one
#: of these, read case-insensitively by :func:`review_verdict_token`. The set is what
#: keel and its hosts actually write, not a guess:
#:
#: * ``LGTM`` — the default of :func:`keel.artifacts.render_review_verdict`, what
#:   ``contracts.py``'s ``review_verdict_template`` renders for an unblocked change, and
#:   what :func:`keel.jury.map_verdict` folds ai-jury's ``APPROVE`` / ``READY`` into
#:   before ``keel review --from-jury`` posts a ballot;
#: * ``APPROVE`` — what the host reviewers post today: every verdict on the keel PRs
#:   from #1405 onward, 631 of the 1,355 verdict comments on the repository;
#: * ``PASS`` — 168 verdicts posted on #918–#992, written by hosts as ``Verdict: pass``.
#:
#: Everything else holds the merge: ``REQUEST_CHANGES`` (keel's own blocked-change
#: template, and the jury's ``NEEDS_INFO``), ``COMMENT``, ``ABSTAIN``, a token keel does
#: not know, and a verdict with no ``Verdict:`` line at all. Inventing an approval for a
#: stance keel does not recognise is the mapping error that cannot be undone — the same
#: rule :data:`keel.jury._VERDICT` states for ballots.
APPROVING_VERDICTS = frozenset({"APPROVE", "LGTM", "PASS"})
#: The non-approving tokens a refusal names as *requesting changes*; any other
#: non-approving token is named by itself (``alice does not approve at <head> (verdict
#: COMMENT)``).
REQUEST_CHANGES_VERDICTS = frozenset({"REQUEST_CHANGES", "CHANGES_REQUESTED", "NEEDS_INFO"})
#: The finding a non-approving review verdict at the current head raises (#1426).
VERDICT_NOT_APPROVED_FINDING = "review-verdict-not-approved"
#: The finding a non-approving jury verdict at the current head raises (#1429).
JURY_NOT_APPROVED_FINDING = "jury-verdict-not-approved"
#: The one consensus the opt-in ``team.jury.comment_consensus`` rule can accept (#1570).
COMMENT_CONSENSUS = "COMMENT"
#: Findings-summary labels that block under the COMMENT-consensus rule, the non-blocking
#: labels it accepts, and the label it leaves out of the follow-up issue (advisory, never
#: gates — ``findings.py``, #1570).
_COMMENT_BLOCKING_LABELS = frozenset({"critical", "major"})
_COMMENT_NON_BLOCKING_LABELS = frozenset({"minor", "nit"})
_COMMENT_ADVISORY_LABEL = "nit"
JURY_VERDICT_MARKER = "keel.jury-verdict.v1"
#: The comment a live ship run posts on its PR right after creating it (#1013). It is
#: the *primary* arming signal for the evidence gate: unlike the branch name it is
#: written by the run itself, so a run that named its branch something else — or whose
#: ledger lives in a per-run worktree CI cannot read — still identifies as a keel ship
#: run. See :func:`gate_decision` for the full arming order.
SHIP_PROVENANCE_MARKER = "keel.ship-provenance.v1"
#: The marker the ship adapter tells a host to post when a finding is deferred rather
#: than fixed. keel core never counts a deferral as evidence; it is listed among the
#: classification markers so a deferral comment reads as *one* artifact instead of
#: being classified by whichever marker its prose happens to name.
DEFERRAL_MARKER = "keel.deferral.v1"
SHIP_ASSESSMENT_HEADING = "### \U0001f6a2 keel ship"
#: The banner the ``keel ship`` CLI prints above its own summary. An assessment pasted
#: raw — without the workflow's Markdown heading — leads with this line instead, so both
#: forms identify the comment. See :func:`_is_ship_assessment`.
SHIP_ASSESSMENT_BANNER = "keel ship \u2014"
DEFAULT_WAIVER_LABEL = "keel:evidence-waived"
TRUSTED_AUTHOR_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
TRUSTED_SHIP_ASSESSMENT_BOTS = frozenset({"github-actions", "github-actions[bot]"})

#: Every marker that *classifies* an evidence comment. Order is the order findings
#: report them in, so a malformed-header message is byte-stable.
CLASSIFICATION_MARKERS: tuple[str, ...] = (
    REVIEW_VERDICT_MARKER,
    JURY_VERDICT_MARKER,
    SHIP_PROVENANCE_MARKER,
    closure.CLOSURE_SCHEMA_VERSION,
    DEFERRAL_MARKER,
)

#: Membership view of :data:`CLASSIFICATION_MARKERS`, which is a tuple because its **order**
#: is the order markers are rendered in. Asking a tuple `x in ...` is a linear scan, and the
#: two places below only ask whether every token is a known marker — a set answers that
#: question by its type rather than by walking. The tuple stays where order matters.
_CLASSIFICATION_MARKERS_SET = frozenset(CLASSIFICATION_MARKERS)

#: The finding raised for a comment whose header names more than one marker.
MALFORMED_MARKER_FINDING = "malformed-evidence-comment"

#: The header fields keel reads off an evidence comment. Closed by design: an
#: unlisted ``key: value`` line is prose, and prose ends the header block (#932).
#: ``panelists`` joins ``vendors`` as a jury-verdict field, because the size of a
#: panel that *is* the review sets the required verdict count (#1015).
_FIELD_RE = re.compile(
    r"^\s*(?P<key>reviewer|head|vendor|model|vendors|panelists)\s*:\s*(?P<value>\S+)\s*$",
    re.IGNORECASE,
)
_HEADER_LINE_RE = re.compile(r"^[A-Za-z0-9_-]+\s*:")
#: A ``Verdict:`` line, as :func:`keel.artifacts.render_review_verdict` writes it. Anchored
#: at the line start, so ``AI Jury verdict:`` and a quoted ``> Verdict:`` are not one.
_VERDICT_LINE_RE = re.compile(r"^\s*verdict\s*:(?P<value>.*)$", re.IGNORECASE)
#: The first word of a verdict line's value: wrapper punctuation (``**``, a backtick, an
#: emoji) is skipped, and the word ends at the first character that is not a letter,
#: ``_`` or ``-`` — so ``APPROVE — minor nits`` and ``APPROVE, minor nits`` both read
#: ``APPROVE``.
_VERDICT_TOKEN_RE = re.compile(r"^[\W_]*(?P<token>[A-Za-z][A-Za-z_-]*)")
#: A jury verdict's consensus line, as :func:`keel.artifacts.render_jury_verdict` writes it:
#: ``AI Jury verdict: REQUEST_CHANGES.`` — the trailing full stop ends the token like any
#: other punctuation does (#1429).
_JURY_VERDICT_LINE_RE = re.compile(r"^\s*AI\s+Jury\s+verdict\s*:(?P<value>.*)$", re.IGNORECASE)
_SHIP_BRANCH_RE = re.compile(r"^(feature|fix|chore|docs|test)/issue-\d+(?:-|$)")
#: The exact wrapper a marker line may wear. Every keel renderer emits its marker as
#: the whole first line, in one of exactly two shapes: bare
#: (``artifacts.render_review_verdict`` / ``render_jury_verdict`` /
#: ``render_ship_provenance``) or wrapped in an HTML comment so it renders invisibly
#: (``closure.render_closure_comment``).
#:
#: These are matched literally, never with a regex. A pattern that treats ``-->`` as
#: *the* comment terminator is wrong about HTML — a browser also ends a comment at
#: ``--!>`` — and a classifier that disagrees with the renderer about where a comment
#: ends is exactly the confusion this module exists to remove (CodeQL
#: ``py/bad-tag-filter``). keel does not need to parse HTML: it needs to recognise the
#: one shape it writes, and refuse everything else.
_HTML_COMMENT_OPEN = "<!--"
_HTML_COMMENT_CLOSE = "-->"

STATUS_PASS = "pass"
#: The finding severity that fails verification on its own, with nothing missing.
BLOCKING_FINDING_SEVERITY = "major"
STATUS_WAITING = "waiting"
STATUS_FAIL = "fail"
STATUSES = (STATUS_PASS, STATUS_WAITING, STATUS_FAIL)

# Evidence phases. An artifact is required in the phase that produces it, mirroring
# the step mapping stepverifier already applies (review -> s7, jury -> s8, closure ->
# s12). The merge gate at s10 asks for PHASE_PRE_MERGE, because the closure comment
# is a post-merge record and requiring it at s10 makes the backbone unsatisfiable.
PHASE_PRE_MERGE = "pre-merge"
PHASE_POST_MERGE = "post-merge"
PHASE_ALL = "all"
PHASES = (PHASE_PRE_MERGE, PHASE_POST_MERGE, PHASE_ALL)


@dataclass(frozen=True)
class EvidenceItem:
    id: str
    kind: str
    required: bool
    description: str
    phase: str = PHASE_PRE_MERGE

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "required": self.required,
            "description": self.description,
            "phase": self.phase,
        }


def gate_active(labels: Sequence[str] | None, gate_label: str) -> bool:
    """Return whether ``gate_label`` is present in ``labels`` (None/empty -> False).

    An empty ``gate_label`` is never active, so a misconfigured (blank) label can
    never silently match — the schema also forbids an empty ``evidence_gate_label``.
    """
    if not gate_label:
        return False
    return gate_label in set(labels or ())


def gate_decision(
    labels: Sequence[str] | None,
    gate_label: str,
    *,
    waiver_label: str = DEFAULT_WAIVER_LABEL,
    head_ref: str | None = None,
    pr_comments: list[dict[str, Any]] | None = None,
    pr_reviews: list[dict[str, Any]] | None = None,
    ledger_records: Sequence[object] | None = None,
) -> dict[str, Any]:
    """Return the fail-closed evidence-gate arming decision.

    Ship provenance arms the gate by default. The only disarm path is an explicit
    waiver label applied by an operator; the legacy gate label remains an
    additional arming signal for already-installed workflows.

    The signals are consulted in this order, and the order is part of the contract
    (documented in ``docs/keel/evidence.md``):

    1. ``operator-waiver-label`` — the one sanctioned disarm, checked first so an
       explicit waiver is never shadowed by an arming signal.
    2. ``gate-label`` — the legacy opt-in label.
    3. ``ship-provenance-comment`` — a trusted PR comment carrying
       :data:`SHIP_PROVENANCE_MARKER`, which a live ship run posts as soon as the PR
       exists. **Ahead of the branch regex on purpose** (#1013): the marker is written
       by the run, the branch name is written by whoever typed it, and a ship run that
       named its branch ``fix/2467-slug`` used to read as a non-keel PR.
    4. ``ship-branch`` — the legacy branch-name fallback for runs that predate the
       marker. Kept, but it is no longer the signal keel relies on.
    5. ``ship-assessment-comment`` / ``review-verdict-marker`` / ``ship-run-ledger`` —
       the remaining after-the-fact traces, unchanged.

    Nothing was removed: every path that armed the gate before still arms it.
    """
    label_set = set(labels or ())
    if waiver_label and waiver_label in label_set:
        return _gate_decision(False, "operator-waiver-label", waiver_label, waived=True)
    if gate_active(labels, gate_label):
        return _gate_decision(True, "gate-label", gate_label)
    if _has_trusted_ship_provenance(pr_comments or []):
        return _gate_decision(True, "ship-provenance-comment", SHIP_PROVENANCE_MARKER)
    if head_ref and _SHIP_BRANCH_RE.search(head_ref):
        return _gate_decision(True, "ship-branch", head_ref)
    if _has_trusted_ship_assessment(pr_comments or []):
        return _gate_decision(True, "ship-assessment-comment", SHIP_ASSESSMENT_HEADING)
    if _has_trusted_review_marker([*(pr_comments or []), *(pr_reviews or [])]):
        return _gate_decision(True, "review-verdict-marker", REVIEW_VERDICT_MARKER)
    if ledger_records:
        return _gate_decision(True, "ship-run-ledger", "ship_run")
    return _gate_decision(False, "no-ship-provenance", None)


def _gate_decision(
    enforced: bool,
    reason: str,
    source: str | None,
    *,
    waived: bool = False,
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "enforced": enforced,
        "waived": waived,
        "reason": reason,
        "source": source,
    }


def _has_trusted_ship_provenance(items: list[dict[str, Any]]) -> bool:
    """True when a trusted PR comment carries the ship-provenance marker.

    Trust is the same fail-closed ``author_association`` check every other evidence
    source uses: an anonymous drive-by comment must not be able to arm — or, more to
    the point, to *look* like it armed — the gate.
    """
    return any(
        _is_trusted_source(item, enforced=True)
        and marker_in_header(_body(item)) == SHIP_PROVENANCE_MARKER
        for item in items
    )


def _has_trusted_ship_assessment(items: list[dict[str, Any]]) -> bool:
    return any(
        _is_ship_assessment_source(item) and _is_ship_assessment(_body(item)) for item in items
    )


def _is_ship_assessment_source(item: dict[str, Any]) -> bool:
    if _is_trusted_source(item, enforced=True):
        return True
    user = item.get("user") if isinstance(item.get("user"), dict) else {}
    login = user.get("login") if isinstance(user.get("login"), str) else None
    return bool(login and login.lower() in TRUSTED_SHIP_ASSESSMENT_BOTS)


def contract_as_dict(
    review_contract: dict[str, Any],
    *,
    dry_run: bool = False,
    enforced: bool = True,
    deferrals: tuple[str, ...] = (),
    phase: str = PHASE_ALL,
) -> dict[str, Any]:
    """Return the required evidence set derived from review/jury flags."""
    return {
        "schema_version": SCHEMA_VERSION,
        "enforced": enforced,
        "phase": phase,
        "source": "review_merge_contract + closure_comment",
        "dry_run_disables_gating": True,
        "fail_closed": True,
        "require_distinct_vendors": _require_distinct_vendors(review_contract),
        "accepted_sources": {
            "closure": ("trusted issue/PR comments carrying keel.closure-comment.v1"),
            "review": (
                "trusted PR review/comment carrying keel.review-verdict.v1 and current head, "
                "whose reviewer's latest Verdict line approves"
            ),
            "jury": "trusted PR comment carrying keel.jury-verdict.v1 and current head",
        },
        "not_accepted": [
            "pull_request_body",
            "chat_summary",
            "untrusted_public_comment",
            "keel_ship_assessment_comment",
        ],
        "deferrals": list(deferrals),
        "required": [
            item.as_dict()
            for item in required_items(review_contract, dry_run=False, enforced=enforced)
        ],
        "active_required": [
            item.as_dict()
            for item in required_items(
                review_contract, dry_run=dry_run, enforced=enforced, phase=phase
            )
        ],
    }


def required_items(
    review_contract: dict[str, Any],
    *,
    dry_run: bool = False,
    enforced: bool = True,
    phase: str = PHASE_ALL,
) -> tuple[EvidenceItem, ...]:
    """Return the tier/flag-derived evidence requirements for ``phase``.

    ``phase`` selects which artifacts are in scope: ``pre-merge`` covers the
    review verdicts and a gating jury verdict (everything that must exist before
    s10 authorizes a merge), ``post-merge`` covers the closure comments s11
    posts, and ``all`` — the default, so existing callers are unchanged — covers
    both. An unknown phase raises, so a typo cannot silently drop requirements.
    """
    if phase not in PHASES:
        raise ValueError(f"unknown evidence phase {phase!r}; expected one of {', '.join(PHASES)}")
    if dry_run or not enforced:
        return ()
    reviewers = review_contract.get("reviewers")
    reviewer_count = reviewers.get("count") if isinstance(reviewers, dict) else 0
    reviewer_count = reviewer_count if isinstance(reviewer_count, int) and reviewer_count > 0 else 0
    jury = review_contract.get("jury")
    jury_required = (
        isinstance(jury, dict) and bool(jury.get("enabled")) and jury.get("mode") == "gating"
    )
    items: list[EvidenceItem] = [
        EvidenceItem(
            "closure-comment-pr",
            "closure",
            True,
            "PR conversation comment with keel.closure-comment.v1 marker",
            PHASE_POST_MERGE,
        ),
        EvidenceItem(
            "closure-comment-issue",
            "closure",
            True,
            "Linked issue comment with keel.closure-comment.v1 marker",
            PHASE_POST_MERGE,
        ),
    ]
    # A jury panel's verdicts are panelist ballots mapped onto s7 evidence by
    # `keel review --from-jury` (#1015): same marker, same head binding, same
    # requirement. The description names the panel that produced them so a
    # missing one sends the operator to the jury run rather than to a host
    # reviewer that was never dispatched.
    review_description = (
        "Distinct posted ai-jury panelist verdict for the current PR"
        if review_panel(review_contract) == JURY_PANEL
        else "Distinct posted s7 reviewer verdict for the current PR"
    )
    for index in range(1, reviewer_count + 1):
        items.append(
            EvidenceItem(
                f"review-verdict-{index}",
                "review",
                True,
                review_description,
                PHASE_PRE_MERGE,
            )
        )
    if jury_required:
        items.append(
            EvidenceItem(
                "jury-verdict",
                "jury",
                True,
                "Posted gating jury verdict comment for the current PR",
                PHASE_PRE_MERGE,
            )
        )
    if phase == PHASE_ALL:
        return tuple(items)
    return tuple(item for item in items if item.phase == phase)


def verify(
    review_contract: dict[str, Any],
    *,
    pr_comments: list[dict[str, Any]] | None = None,
    issue_comments: list[dict[str, Any]] | None = None,
    pr_reviews: list[dict[str, Any]] | None = None,
    pr_body: str | None = None,
    pr_title: str = "",
    pr_labels: Sequence[str] | None = None,
    head_sha: str | None = None,
    covered_heads: Collection[str] = (),
    ledger_record: dict[str, Any] | None = None,
    dry_run: bool = False,
    enforced: bool = True,
    deferrals: tuple[str, ...] = (),
    phase: str = PHASE_ALL,
    require_armed: bool = False,
    waived: bool = False,
) -> dict[str, Any]:
    """Verify required evidence artifacts and return a deterministic report.

    ``phase`` narrows the requirement set to the artifacts that phase produces;
    see :func:`required_items`. The s10 merge gate passes ``pre-merge`` so it
    does not demand the closure comments s11 has not written yet.

    ``require_armed`` closes the vacuous-pass hole: with the gate unarmed there
    are no requirements, so the report would otherwise pass without having
    checked anything, and a green result could not be told apart from "could not
    tell whether this was a ship run". When set, an unarmed gate is a blocking
    finding instead. A deliberately non-ship PR still goes green through the
    operator waiver label, which disarms explicitly rather than by accident.

    When ``ledger_record`` is the ship_run record for this PR, a closure comment
    only counts when its content matches the canonical render of that record
    (closure-comment fidelity). Without a record the marker-only behavior holds.

    Every comment is classified by :func:`marker_in_header` — the marker on its
    header line, never one quoted in its prose. A header naming two markers is
    malformed: it is excluded from every count and reported as an advisory
    ``malformed-evidence-comment`` finding.

    When the gate is active, ``pr_labels`` are additionally checked for the
    mandatory ``agent:<vendor>`` attribution label (and cross-checked against the
    ledger implementer vendor when a record is present); see
    :func:`attribution_check`. The labels are separately checked against keel's own
    vocabulary — what :func:`keel.agents.attribution` produces from the ledger's
    ``actors.implementer`` — by :func:`attribution_vocabulary_check`, which catches a
    hand-composed label that happens to agree with a hand-written ledger value.
    """
    del pr_body  # Explicitly not accepted as evidence.
    items = required_items(review_contract, dry_run=dry_run, enforced=enforced, phase=phase)
    deferred = set(deferrals)
    # One tally, with the pull request's title. Counts, vendor provenance, substance
    # and not-approved all read this result, so a title restatement cannot count in
    # one of them and be refused in another (#1590).
    review_items = [*(pr_comments or []), *(pr_reviews or [])]
    tally = _review_tally(
        review_items,
        head_sha=head_sha,
        covered_heads=covered_heads,
        enforced=enforced,
        pr_title=pr_title,
    )
    counts = _evidence_counts(
        pr_comments=pr_comments or [],
        issue_comments=issue_comments or [],
        head_sha=head_sha,
        covered_heads=covered_heads,
        enforced=enforced,
        ledger_record=ledger_record,
        review_tally=tally,
    )
    findings = _run_context_findings(
        pr_comments=pr_comments or [],
        issue_comments=issue_comments or [],
        enforced=enforced,
        ledger_record=ledger_record,
    )
    mismatch = _closure_mismatch_scopes(
        pr_comments=pr_comments or [],
        issue_comments=issue_comments or [],
        enforced=enforced,
        ledger_record=ledger_record,
    )
    # A jury whose standing consensus does not approve (#1429) leaves `jury-verdict`
    # unsatisfied *and* says why, by name: unsatisfied alone would read as "missing" and
    # hide a comment that is on the pull request. It blocks only where the jury verdict is
    # a requirement — an advisory panel's rejection is reported, never gated on, which is
    # what advisory means.
    jury_required = any(
        item.id == "jury-verdict"
        and not (item.id in deferred or item.kind in deferred or "all" in deferred)
        for item in items
    )
    # The opt-in COMMENT-consensus rule (#1570): a COMMENT panel with no blocking finding
    # and enough approving reviewers at the head satisfies `jury-verdict`. When it is on
    # and does not apply, the refusal below says which of its conditions failed.
    # Only where `jury-verdict` is required: an advisory panel has no requirement to meet,
    # and its COMMENT is reported as it always was, with no follow-up filed for it.
    consensus = (
        comment_consensus(
            review_contract,
            pr_comments or [],
            pr_reviews or [],
            head_sha=head_sha,
            covered_heads=covered_heads,
            enforced=enforced,
            pr_title=pr_title,
        )
        if jury_required
        else None
    )
    consensus_applied = consensus is not None and consensus["applied"]
    if consensus_applied:
        counts["jury_verdict"] = 1
    jury_refusal = (
        None
        if consensus_applied
        else _jury_not_approved_finding(
            pr_comments or [],
            head_sha=head_sha,
            covered_heads=covered_heads,
            enforced=enforced,
            blocking=jury_required,
            comment_rule=consensus,
        )
    )
    results = []
    for item in items:
        present = _is_present(item, counts)
        is_deferred = item.id in deferred or item.kind in deferred or "all" in deferred
        ok = present or is_deferred
        results.append(
            {
                "id": item.id,
                "kind": item.kind,
                "required": item.required,
                "present": present,
                "deferred": is_deferred,
                "ok": ok,
                "reason": None
                if ok
                else (
                    jury_refusal["message"]
                    if item.id == "jury-verdict" and jury_refusal is not None
                    else _result_reason(item, mismatch)
                ),
            }
        )
    missing = [result["id"] for result in results if not result["ok"]]
    distinct = _distinct_vendor_finding(
        review_contract,
        items=items,
        deferred=deferred,
        review_tally=tally,
    )
    if distinct is not None:
        findings = [*findings, distinct]
    substance, substance_notes = _substance_from_tally(tally, enforced=enforced)
    findings = [*findings, *substance]
    # A reviewer whose standing verdict does not approve holds the merge by name (#1426):
    # the counts above leave them out, and this says why instead of letting another
    # reviewer's approval make up the number. Same tally as the counts (#1590).
    findings = [*findings, *_not_approved_findings(tally, enforced=enforced)]
    if jury_refusal is not None:
        findings = [*findings, jury_refusal]
    findings = [
        *findings,
        *_malformed_marker_findings(
            [*(pr_comments or []), *(issue_comments or []), *(pr_reviews or [])],
            enforced=enforced,
        ),
    ]
    attribution = _attribution_finding(
        pr_labels=pr_labels,
        enforced=enforced and not dry_run,
        ledger_record=ledger_record,
    )
    if attribution is not None:
        findings = [*findings, attribution]
    model_label = _attribution_model_finding(pr_labels=pr_labels, enforced=enforced and not dry_run)
    if model_label is not None:
        findings = [*findings, model_label]
    vocabulary = _attribution_vocabulary_finding(
        pr_labels=pr_labels,
        enforced=enforced and not dry_run,
        ledger_record=ledger_record,
    )
    if vocabulary is not None:
        findings = [*findings, vocabulary]
    unarmed = _unarmed_finding(
        enforced=enforced,
        dry_run=dry_run,
        require_armed=require_armed,
        waived=waived,
    )
    if unarmed is not None:
        findings = [*findings, unarmed]
    blocking_findings = [f for f in findings if f["severity"] == BLOCKING_FINDING_SEVERITY]
    has_mismatch = bool(mismatch)
    if not missing and not blocking_findings:
        status = STATUS_PASS
    elif blocking_findings or has_mismatch:
        status = STATUS_FAIL
    else:
        status = STATUS_WAITING
    return {
        "schema_version": SCHEMA_VERSION,
        "status": status,
        "dry_run": dry_run,
        "enforced": enforced,
        "phase": phase,
        "required_count": len(items),
        "missing": missing,
        "results": results,
        "counts": counts,
        "findings": findings,
        "notes": substance_notes,
        "comment_consensus": consensus,
    }


def comment_consensus(
    review_contract: dict[str, Any],
    pr_comments: list[dict[str, Any]],
    pr_reviews: list[dict[str, Any]],
    *,
    head_sha: str | None,
    covered_heads: Collection[str] = (),
    enforced: bool = True,
    pr_title: str = "",
) -> dict[str, Any] | None:
    """Whether the opt-in COMMENT-consensus rule satisfies ``jury-verdict`` here (#1570).

    ``None`` when the rule has nothing to say: it is off on this contract
    (``jury.comment_consensus`` is not a count), no jury verdict stands for the head, or
    the standing consensus is not ``COMMENT`` — an approval needs no rule, and
    ``REQUEST_CHANGES``, ``ABSTAIN``, ``NO_QUORUM`` or an unreadable line is a hard stop
    this rule never relaxes.

    Otherwise a record: ``applied`` and, when it is not, the ``reason`` naming the first
    condition that failed. All of these must hold, and each fails closed:

    * **a resolved head** (:func:`keel.juryavail.is_pinnable_head`). This rule removes a
      requirement, so — like the vendor count (#1069) — it is never read off a blank head;
    * **a findings summary keel rendered** (:func:`keel.artifacts.jury_verdict_summary`),
      because "unreadable" is never the same answer as "no findings";
    * **no** ``critical`` / ``major`` **item** in it, and every item labeled ``minor`` or
      ``nit`` (any unrecognised or missing severity blocks, #1570);
    * **no review verdict at the head that fails to approve**, and **at least
      ``min_approvals`` distinct approving ones** — the same tally the
      ``review-verdict-N`` items count (:func:`_review_tally`: trusted, head-pinned, with
      substance, judged at each reviewer's latest word), at the head under verification or
      a head it covers by capture commits alone.

    ``minors`` are the summary's remaining items, nits left out: what ``keel merge`` files
    as the follow-up issue when the rule is what passed the gate.
    """
    jury = review_contract.get("jury")
    required = jury.get("comment_consensus") if isinstance(jury, dict) else None
    if isinstance(required, bool) or not isinstance(required, int):
        return None
    standing = _standing_jury_verdict(
        pr_comments, head_sha=head_sha, covered_heads=covered_heads, enforced=enforced
    )
    if standing is None:
        return None
    body = _body(standing)
    if jury_verdict_token(body) != COMMENT_CONSENSUS:
        return None
    record: dict[str, Any] = {
        "applied": False,
        "reason": None,
        "head": _verdict_head(standing, body),
        "required_approvals": required,
        "approvals": 0,
        "minors": [],
    }
    if not juryavail.is_pinnable_head(head_sha):
        record["reason"] = "no head was resolved to hold the review verdicts to"
        return record
    # Imported here: `artifacts` renders the verdict this module reads and imports it.
    from . import artifacts

    summary = artifacts.jury_verdict_summary(body)
    if summary is None:
        record["reason"] = "its findings summary is not one keel rendered and cannot be read"
        return record
    # Fail closed on unknown severities (#1570): only an explicit `minor:` or `nit:` item
    # is non-blocking; anything else (no `:`, `blocker:`, empty or unknown token) holds.
    labelled = [
        (item.partition(":")[0].strip().lower() if ":" in item else "", item) for item in summary
    ]
    blocking = [item for label, item in labelled if label in _COMMENT_BLOCKING_LABELS]
    if blocking:
        record["reason"] = f"its findings summary carries a blocking finding ({blocking[0]})"
        return record
    unrecognised = [item for label, item in labelled if label not in _COMMENT_NON_BLOCKING_LABELS]
    if unrecognised:
        record["reason"] = (
            "its findings summary carries an item with an unrecognised severity "
            f"({unrecognised[0]})"
        )
        return record
    tally = _review_tally(
        [*pr_comments, *pr_reviews],
        head_sha=head_sha,
        covered_heads=covered_heads,
        enforced=enforced,
        pr_title=pr_title,
    )
    record["approvals"] = len(tally.accepted)
    if tally.not_approved:
        record["reason"] = f"{len(tally.not_approved)} review verdict(s) at the head do not approve"
        return record
    if len(tally.accepted) < required:
        record["reason"] = (
            f"{len(tally.accepted)} of {required} required approving review verdicts at the head"
        )
        return record
    record["applied"] = True
    record["minors"] = [item for label, item in labelled if label != _COMMENT_ADVISORY_LABEL]
    return record


def refusal_reason(verification: dict[str, Any]) -> str:
    """Why a verification that is not a pass refuses the merge, naming everything (#1420).

    Every missing item, then every blocking finding's message. A finding can fail the
    verification with nothing missing — ``attribution-label`` on a pull request whose
    review verdicts are all there — and a reason built from ``missing`` alone then read
    ``missing evidence: `` with nothing after it, which names no cause at all. Never empty:
    a verification that names neither says its status.
    """
    missing = [str(item) for item in verification.get("missing") or ()]
    blocking = [
        f"{finding.get('id')}: {finding.get('message')}"
        for finding in verification.get("findings") or ()
        if isinstance(finding, dict) and finding.get("severity") == BLOCKING_FINDING_SEVERITY
    ]
    parts: list[str] = []
    if missing:
        parts.append(f"missing evidence: {', '.join(missing)}")
    if blocking:
        parts.append(f"blocking finding(s): {'; '.join(blocking)}")
    return "; ".join(parts) or f"evidence verification is {verification.get('status')}"


def _require_distinct_vendors(review_contract: dict[str, Any]) -> bool:
    reviewers = review_contract.get("reviewers")
    return bool(reviewers.get("require_distinct_vendors")) if isinstance(reviewers, dict) else False


def review_panel(review_contract: dict[str, Any]) -> str:
    """Who the reviewers are on this contract: ``reviewers`` or ``jury`` (#1015).

    A missing or malformed ``reviewers`` block reads as the host bench, which is
    the stricter of the two answers everywhere this is asked.
    """
    reviewers = review_contract.get("reviewers")
    panel = reviewers.get("panel") if isinstance(reviewers, dict) else None
    return panel if isinstance(panel, str) and panel else "reviewers"


def _minimum_jury_vendors(review_contract: dict[str, Any]) -> int:
    """``jury.minimum_vendors`` from the contract, with the schema floor as fallback."""
    jury = review_contract.get("jury")
    minimum = jury.get("minimum_vendors") if isinstance(jury, dict) else None
    if isinstance(minimum, int) and not isinstance(minimum, bool) and minimum > 0:
        return minimum
    return DEFAULT_MINIMUM_JURY_VENDORS


def _insubstantial_note(key: str, reason: str, why: str) -> dict[str, str]:
    """A stale insubstantial verdict, reported beside the findings and never blocking."""
    if why == "replaced":
        tail = "Not blocking: a newer verdict from this reviewer replaces it."
    else:
        tail = "Not blocking: pinned to an earlier head."
    return {
        "id": "review-verdict-insubstantial",
        "message": f"{key}: {reason}. {tail}",
    }


def _substance_from_tally(
    tally: _ReviewTally, *, enforced: bool
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Blocking insubstantial findings, and the notes for the ones that do not block.

    A finding is ``minor`` when the gate is not enforced, mirroring the other
    content findings: an advisory run should say what it saw without failing.
    """
    findings = [
        {
            "id": "review-verdict-insubstantial",
            "severity": "major" if enforced else "minor",
            "kind": "review",
            "message": f"{key}: {reason}.",
        }
        for key, reason in sorted(tally.insubstantial)
    ]
    notes = [_insubstantial_note(key, reason, why) for key, reason, why in sorted(tally.notes)]
    return findings, notes


def _verdict_substance_report(
    items: list[dict[str, Any]],
    *,
    head_sha: str | None,
    covered_heads: Collection[str] = (),
    enforced: bool,
    pr_title: str,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Blocking insubstantial findings, and the notes for the ones that do not block.

    One implementation of the #1590 rule, shared by the pre-merge surfaces
    (:func:`blocking_insubstantial_verdicts`). :func:`verify` uses the same
    reading off the tally it already built, so the two cannot diverge. A finding
    is ``minor`` when the gate is not enforced.
    """
    tally = _review_tally(
        items, head_sha=head_sha, covered_heads=covered_heads, enforced=enforced, pr_title=pr_title
    )
    return _substance_from_tally(tally, enforced=enforced)


def blocking_insubstantial_verdicts(
    items: list[dict[str, Any]],
    *,
    head_sha: str | None,
    covered_heads: Collection[str] = (),
    enforced: bool = True,
    pr_title: str = "",
) -> list[dict[str, Any]]:
    """The insubstantial-verdict findings :func:`verify` would block on (#1590).

    The same report, not a second reading of the rule. ``keel review --live`` and
    ``keel ship`` call this before the merge so a blocking verdict is said before
    the CI wait. Notes (a replaced verdict, or one pinned to an earlier head) are
    not included: they do not block.
    """
    findings, _notes = _verdict_substance_report(
        items, head_sha=head_sha, covered_heads=covered_heads, enforced=enforced, pr_title=pr_title
    )
    return findings


def _malformed_marker_findings(
    items: list[dict[str, Any]],
    *,
    enforced: bool,
) -> list[dict[str, Any]]:
    """One finding per trusted comment whose header names more than one marker.

    Such a header does not say which artifact the comment is, so
    :func:`marker_in_header` refuses to classify it and the comment counts toward
    nothing. Excluding it silently would reproduce the failure #926 named — a
    comment sitting right there on the PR, reported as missing evidence — so the
    exclusion is stated instead of inferred.

    ``minor``, never blocking: the comment is malformed, not fraudulent, and the
    requirement it failed to satisfy already fails on its own.
    """
    findings: list[dict[str, Any]] = []
    for item in items:
        if not _is_trusted_source(item, enforced=enforced):
            continue
        markers = header_markers(_body(item))
        if len(markers) < 2:
            continue
        findings.append(
            {
                "id": MALFORMED_MARKER_FINDING,
                "severity": "minor",
                "kind": "evidence",
                "message": (
                    "Comment header carries more than one keel marker "
                    f"({', '.join(markers)}); it is excluded from evidence."
                ),
            }
        )
    return findings


def _distinct_vendor_finding(
    review_contract: dict[str, Any],
    *,
    items: tuple[EvidenceItem, ...],
    deferred: set[str],
    review_tally: _ReviewTally,
) -> dict[str, Any] | None:
    """Return a blocking finding when the optional vendor-distinctness check fails.

    Off by default: ``None`` unless ``reviewers.require_distinct_vendors`` is set
    on the contract. Skipped when review evidence is deferred so the knob never
    overrides an explicit deferral. Vendors are the tally :func:`verify` already
    built with the pull request title, so a title restatement lends no vendor (#1590).
    """
    if not _require_distinct_vendors(review_contract):
        return None
    if "review" in deferred or "all" in deferred:
        return None
    required = sum(1 for item in items if item.kind == "review" and item.id not in deferred)
    if required <= 0:
        return None
    provenance = review_tally.vendors
    if review_panel(review_contract) == JURY_PANEL:
        result = panel_vendor_check(
            list(provenance.values()),
            required_count=required,
            minimum_vendors=_minimum_jury_vendors(review_contract),
        )
    else:
        result = distinct_vendor_check(list(provenance.values()), required_count=required)
    if result["ok"]:
        return None
    return {
        "id": "review-vendor-distinctness",
        "severity": "major",
        "kind": "review",
        "message": f"require_distinct_vendors: {result['reason']}.",
    }


_CLOSURE_MISMATCH_REASON = "closure comment does not match the ship_run ledger record"


def _result_reason(item: EvidenceItem, mismatch: set[str]) -> str:
    if item.id == "closure-comment-pr" and "pr" in mismatch:
        return _CLOSURE_MISMATCH_REASON
    if item.id == "closure-comment-issue" and "issue" in mismatch:
        return _CLOSURE_MISMATCH_REASON
    return f"missing required evidence: {item.id}"


def _closure_mismatch_scopes(
    *,
    pr_comments: list[dict[str, Any]],
    issue_comments: list[dict[str, Any]],
    enforced: bool,
    ledger_record: dict[str, Any] | None,
) -> set[str]:
    """Return scopes ({"pr"}/{"issue"}) where a marker closure mismatched the ledger.

    A scope is reported only when a trusted marker-bearing closure exists but none
    of them match the record — so a stale comment alongside a correct re-post does
    not produce a misleading mismatch reason.
    """
    if ledger_record is None:
        return set()
    scopes: set[str] = set()
    for scope, comments in (("pr", pr_comments), ("issue", issue_comments)):
        markered = [
            comment
            for comment in comments
            if _is_trusted_source(comment, enforced=enforced)
            and _has_closure_marker(_body(comment))
        ]
        if markered and not any(
            closure_body_matches_record(_body(comment), ledger_record) for comment in markered
        ):
            scopes.add(scope)
    return scopes


def _evidence_counts(
    *,
    pr_comments: list[dict[str, Any]],
    issue_comments: list[dict[str, Any]],
    head_sha: str | None = None,
    covered_heads: Collection[str] = (),
    enforced: bool = True,
    ledger_record: dict[str, Any] | None = None,
    review_tally: _ReviewTally,
) -> dict[str, int]:
    """Count each artifact. Review verdicts are ``review_tally``'s accepted keys.

    That tally was built with the pull request title, so a verdict that only
    restates the title does not count here either (#1590).
    """
    return {
        "closure_pr": sum(
            _is_closure_comment(comment, enforced=enforced, record=ledger_record)
            for comment in pr_comments
        ),
        "closure_issue": sum(
            _is_closure_comment(comment, enforced=enforced, record=ledger_record)
            for comment in issue_comments
        ),
        "review_verdict": len(review_tally.accepted),
        # The jury requirement is met by the *standing* jury verdict at the head, and only
        # when its consensus approves (#1429); a rejection is reported by
        # `_jury_not_approved_finding` rather than counted.
        "jury_verdict": int(
            jury_verdict_approves(
                _body(
                    _standing_jury_verdict(
                        pr_comments,
                        head_sha=head_sha,
                        covered_heads=covered_heads,
                        enforced=enforced,
                    )
                    or {}
                )
            )
        ),
    }


def _is_present(item: EvidenceItem, counts: dict[str, int]) -> bool:
    if item.id == "closure-comment-pr":
        return counts["closure_pr"] >= 1
    if item.id == "closure-comment-issue":
        return counts["closure_issue"] >= 1
    if item.kind == "review":
        index = int(item.id.rsplit("-", 1)[1])
        return counts["review_verdict"] >= index
    if item.id == "jury-verdict":
        return counts["jury_verdict"] >= 1
    return False


def _body(item: dict[str, Any]) -> str:
    body = item.get("body")
    return body if isinstance(body, str) else ""


def _header_line(body: str) -> str:
    """``body``'s header line: its first *non-empty* line, stripped.

    Leading blank lines are skipped rather than treated as the end, for the same
    reason :func:`_fields` skips them — a GitHub comment body routinely begins
    with a newline. Everything after that line is prose.
    """
    for raw_line in (body or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        return line
    return ""


def _unwrap_html_comment(line: str) -> str:
    """Strip one literal ``<!-- … -->`` wrapper from ``line``, or return it unchanged.

    Deliberately not a regex and deliberately not an HTML parser: the only
    wrapper keel has to recognise is the one
    :func:`keel.closure.render_closure_comment` writes. Anything else — an
    unterminated ``<!--``, a ``--!>`` close, a second wrapper on the same line —
    is left intact, so the marker check below sees the delimiters as tokens and
    refuses to classify the comment. Failing to recognise a hand-rolled wrapper
    costs a comment its classification; guessing at one would let a body render
    as an invisible comment while counting as evidence.
    """
    if (
        line.startswith(_HTML_COMMENT_OPEN)
        and line.endswith(_HTML_COMMENT_CLOSE)
        and len(line) >= len(_HTML_COMMENT_OPEN) + len(_HTML_COMMENT_CLOSE)
    ):
        return line[len(_HTML_COMMENT_OPEN) : -len(_HTML_COMMENT_CLOSE)].strip()
    return line


def header_markers(body: str) -> tuple[str, ...]:
    """Return the distinct :data:`CLASSIFICATION_MARKERS` ``body``'s header carries.

    The header line, once unwrapped, must consist of markers and nothing else —
    that is exactly what every renderer emits, and it is what separates a marker
    line from a sentence that happens to name one. So this is empty for an
    ordinary comment (including one whose first line *mentions* a marker in
    prose, and one wearing a wrapper keel does not write), one entry for a
    well-formed artifact, and two or more for a malformed one, which
    :func:`marker_in_header` refuses to classify and
    :func:`_malformed_marker_findings` reports.
    """
    tokens = _unwrap_html_comment(_header_line(body)).split()
    if not tokens or not _CLASSIFICATION_MARKERS_SET.issuperset(tokens):
        return ()
    return tuple(marker for marker in CLASSIFICATION_MARKERS if marker in tokens)


def marker_in_header(body: str) -> str | None:
    """Return the single keel marker ``body`` is anchored to, or ``None`` (#1026).

    **The header block is the only place a marker classifies a comment.** A marker
    further down is prose — a reviewer writing "I checked the jury-verdict marker
    handling" is quoting a string, not filing a jury verdict. Testing
    ``MARKER in body`` could not tell the two apart: two `keel.review-verdict.v1`
    comments whose scope mentioned ``keel.jury-verdict.v1`` were counted as
    ``jury_verdict: 2, review_verdict: 0``, and the review that happened was
    invisible to the gate.

    ``None`` for a comment that carries no marker *and* for one whose header
    carries several: a header naming two artifacts does not say which one it is,
    so it is excluded rather than counted for either.
    """
    markers = header_markers(body)
    return markers[0] if len(markers) == 1 else None


def _has_closure_marker(body: str) -> bool:
    return marker_in_header(body) == closure.CLOSURE_SCHEMA_VERSION


#: The idempotency marker ``keel post-comment`` appends to a posted body so a re-post
#: can find and edit its own comment. It is transport bookkeeping, not content, so it is
#: stripped before a closure body is compared to its canonical render.
#:
#: Matched in the *exact* form the transport emits — a run id, then the close, then end
#: of line. A permissive ``.*?`` would let a trusted author smuggle arbitrary text past
#: the verbatim comparison: an HTML comment ends at its first ``-->``, so anything after
#: that renders visibly on the page while the whole line still normalizes away.
RUN_ID_MARKER_RE = re.compile(r"^\s*<!--\s*keel\.run-id:\s*[\w.:@/+-]+\s*-->\s*$")


def _normalize_closure_body(body: str) -> str:
    """Normalize a closure body for content comparison.

    Robust to harmless formatting drift but sensitive to real content changes:
    trailing whitespace is stripped per line, runs of blank lines collapse to a
    single blank line, and leading/trailing blank lines are dropped.

    The transport's ``keel.run-id`` marker line is dropped too. Without that, closure
    fidelity and post-comment idempotency were mutually exclusive: the marker is what
    lets a re-post edit its own comment instead of duplicating, and its presence made
    the body differ from the canonical render.
    """
    lines = [line.rstrip() for line in body.splitlines() if not RUN_ID_MARKER_RE.match(line)]
    normalized: list[str] = []
    for line in lines:
        if not line and (not normalized or not normalized[-1]):
            continue
        normalized.append(line)
    while normalized and not normalized[-1]:
        normalized.pop()
    return "\n".join(normalized)


def closure_body_matches_record(body: str, record: dict[str, Any]) -> bool:
    """Return whether ``body`` matches the canonical render of ``record``."""
    expected = closure.render_closure_comment(record)
    return _normalize_closure_body(body) == _normalize_closure_body(expected)


def _is_closure_comment(
    item: dict[str, Any],
    *,
    enforced: bool = True,
    record: dict[str, Any] | None = None,
) -> bool:
    if not _is_trusted_source(item, enforced=enforced):
        return False
    if not _has_closure_marker(_body(item)):
        return False
    if record is None:
        return True
    return closure_body_matches_record(_body(item), record)


def _run_context_findings(
    *,
    pr_comments: list[dict[str, Any]],
    issue_comments: list[dict[str, Any]],
    enforced: bool,
    ledger_record: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    comments = [*pr_comments, *issue_comments]
    findings: list[dict[str, Any]] = []
    for item in comments:
        if not _is_closure_comment(item, enforced=enforced, record=ledger_record):
            continue
        body = _body(item)
        if _has_empty_run_context(body):
            findings.append(
                {
                    "id": "run-context-empty",
                    "severity": "major" if enforced else "minor",
                    "kind": "closure",
                    "message": "Closure comment Run context is fully degraded.",
                }
            )
    return findings


def _has_empty_run_context(body: str) -> bool:
    if "### Run context" not in body:
        return False
    fields = _run_context_fields(body)
    return fields == {
        "host agent": "unknown",
        "transport": "unknown",
        "profile": "unknown",
        "jury": "off",
        "consent": "unknown (scopes: none)",
    }


def _run_context_fields(body: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    in_block = False
    for line in body.splitlines():
        if line.strip() == "### Run context":
            in_block = True
            continue
        if in_block and line.startswith("### "):
            break
        if not in_block:
            continue
        match = re.match(r"^-\s+\*\*(?P<key>[^*]+):\*\*\s+(?P<value>.+?)\s*$", line)
        if match:
            fields[match.group("key").strip().lower()] = match.group("value").strip().lower()
    return fields


def _is_trusted_source(item: dict[str, Any], *, enforced: bool = True) -> bool:
    """Return whether GitHub marks this evidence source as trusted.

    Live GitHub comment/review payloads include ``author_association``. Enforced
    evidence fails closed when that field is absent because offline fixtures are
    agent-writable and must not manufacture trust. Untrusted explicit
    associations fail closed even if the author type is ``Bot``.
    """
    association = item.get("author_association")
    if association is None:
        return not enforced
    if isinstance(association, str) and association.upper() in TRUSTED_AUTHOR_ASSOCIATIONS:
        return True
    return False


def _is_ship_assessment(body: str) -> bool:
    """Whether ``body`` is a ship assessment comment, decided by its header (#1035).

    Header-anchored for the same reason markers are (#1026): this is consulted as an
    *exclusion* by :func:`_is_review_verdict_body` and :func:`_is_jury_verdict`, so a
    whole-body substring test let a reviewer disarm their own verdict by quoting the
    heading while describing what they reviewed ("the ``### \U0001f6a2 keel ship``
    comment claims the gates passed, but…"). The verdict was then silently uncounted
    and ``evidence-verify`` reported it missing from a PR it was sitting on.

    The heading is a Markdown heading rather than a versioned ``keel.*.v1`` marker, so
    it cannot join :data:`CLASSIFICATION_MARKERS`; it gets the same anchoring instead.
    A real assessment leads with the heading (the workflow writes it first) or with the
    CLI's own banner, so nothing that armed the gate through a genuine assessment
    comment stops arming it.
    """
    header = _header_line(body)
    return header.startswith(SHIP_ASSESSMENT_HEADING) or header.startswith(SHIP_ASSESSMENT_BANNER)


def count_review_verdicts(
    pr_comments: list[dict[str, Any]] | None = None,
    pr_reviews: list[dict[str, Any]] | None = None,
    *,
    head_sha: str | None = None,
    covered_heads: Collection[str] = (),
    enforced: bool = True,
    pr_title: str = "",
) -> int:
    """Count distinct trusted review-verdict reviewers for a PR.

    This is the same evidence-side counting the verify report uses for the
    ``review`` items: it collapses idempotent re-posts by the same reviewer to
    one verdict and only counts trusted, head-bound verdicts whose reviewer's
    latest ``Verdict:`` line approves and has substance (#1426, #1590) — a
    reviewer who requested changes, or whose latest verdict is thin, reviewed
    but did not pass the change. Reused by capture reconcile to
    cross-check the ledger's recorded reviewer count.
    """
    keys = _review_evidence_keys(
        [*(pr_comments or []), *(pr_reviews or [])],
        head_sha=head_sha,
        covered_heads=covered_heads,
        enforced=enforced,
        pr_title=pr_title,
    )
    return len(keys)


def _review_evidence_keys(
    items: list[dict[str, Any]],
    *,
    head_sha: str | None = None,
    covered_heads: Collection[str] = (),
    enforced: bool = True,
    pr_title: str = "",
) -> set[str]:
    keys, _ = _review_evidence_keys_and_rejections(
        items, head_sha=head_sha, covered_heads=covered_heads, enforced=enforced, pr_title=pr_title
    )
    return keys


def verdict_reviewers(
    items: list[dict[str, Any]],
    *,
    head_sha: str | None = None,
    covered_heads: Collection[str] = (),
    enforced: bool = True,
    pr_title: str = "",
) -> tuple[str, ...]:
    """The reviewers whose verdicts count for ``head_sha``, by name, sorted (#1422).

    The verdicts :func:`verify` counts toward ``review-verdict-N`` — trusted, head-pinned,
    with substance, and approving at the reviewer's latest word (#1426), so a reviewer who
    requested changes is not listed as having passed it — named by their ``reviewer:``
    field, else by the commenter's login. ``pr_title`` is the same novelty check the
    gate uses: a verdict that only restates the title is not named as having passed
    (#1590). A verdict keyed only by its body names nobody and is left out. This is what
    a closure comment written after the merge says reviewed the change, read off the pull
    request rather than recalled.
    """
    keys = _review_evidence_keys(
        items,
        head_sha=head_sha,
        covered_heads=covered_heads,
        enforced=enforced,
        pr_title=pr_title,
    )
    names = []
    for key in keys:
        kind, _, name = key.partition(":")
        if kind in ("reviewer", "user"):
            names.append(name)
    return tuple(sorted(names))


@dataclass(frozen=True)
class _ReviewTally:
    """What the review verdicts at a head add up to, per reviewer (#1426).

    ``accepted`` are the reviewer keys whose verdict counts toward ``review-verdict-N``;
    ``vendors`` maps each of them to its declared vendor (or ``None``). ``insubstantial``
    are the ``(key, reason)`` pairs refused for naming nothing (#926) — only a reviewer's
    latest verdict among those that answer for this head, and only when it is pinned to
    the current head (#1590). ``notes`` are the older insubstantial verdicts that do not
    block. ``not_approved`` are the ``(key, token, head)`` triples of reviewers whose
    standing verdict does not approve (``token`` is ``None`` when it has no readable
    ``Verdict:`` line). Refusals are reported, never dropped.
    """

    accepted: frozenset[str]
    vendors: dict[str, str | None]
    insubstantial: tuple[tuple[str, str], ...]
    not_approved: tuple[tuple[str, str | None, str], ...]
    #: ``(key, reason, why)`` for an insubstantial verdict that does not block (#1590).
    #: ``why`` is ``replaced`` (a newer verdict from the same reviewer that answers for
    #: this head) or ``earlier-head``.
    notes: tuple[tuple[str, str, str], ...] = ()


def _posted_at(item: dict[str, Any]) -> str:
    """When ``item`` was posted, as GitHub's ISO-8601 string, or ``""`` when unknown.

    An issue comment carries ``created_at`` and a pull-request review ``submitted_at``.
    ``updated_at`` is deliberately not read: editing an old approval (a typo fix, an
    idempotent re-post of the same run's comment) must not make it outrank a rejection
    posted after it. ISO-8601 UTC strings order lexically, so no clock is parsed.
    """
    for field in ("created_at", "submitted_at"):
        value = item.get(field)
        if isinstance(value, str) and value:
            return value
    return ""


def review_verdict_token(body: str) -> str | None:
    """The upper-cased first word of ``body``'s first ``Verdict:`` line, or ``None`` (#1426).

    The line is the one :func:`keel.artifacts.render_review_verdict` writes
    (``Verdict: <verdict>``); it is found anywhere in the comment, header block included,
    but only at the start of a line. The first word is read case-insensitively, with
    wrapper punctuation skipped and ``-`` spelled ``_``, so ``APPROVE — minor nits``,
    ``**lgtm**`` and ``request-changes`` read ``APPROVE``, ``LGTM`` and
    ``REQUEST_CHANGES``. ``None`` when the comment has no such line or the line has no
    word, which :func:`verdict_approves` treats as not an approval.
    """
    return _line_token(body, _VERDICT_LINE_RE)


def _line_token(body: str, line_re: re.Pattern[str]) -> str | None:
    """The first word of the first line ``line_re`` matches, read as a verdict token."""
    for line in body.splitlines():
        match = line_re.match(line)
        if match is None:
            continue
        token = _VERDICT_TOKEN_RE.match(match.group("value").strip())
        return token.group("token").upper().replace("-", "_") if token else None
    return None


def verdict_approves(body: str) -> bool:
    """Whether a review verdict's ``Verdict:`` line approves (:data:`APPROVING_VERDICTS`)."""
    return review_verdict_token(body) in APPROVING_VERDICTS


def jury_verdict_token(body: str) -> str | None:
    """The consensus token on a jury verdict's ``AI Jury verdict:`` line, or ``None`` (#1429).

    Read exactly as :func:`review_verdict_token` reads a review's ``Verdict:`` line — first
    word, any case, wrapper punctuation skipped, ``-`` spelled ``_`` — off the line
    :func:`keel.artifacts.render_jury_verdict` writes, ``AI Jury verdict: <verdict>.``, so
    its trailing full stop is not part of the token. ``None`` when there is no such line or
    it carries no word.
    """
    return _line_token(body, _JURY_VERDICT_LINE_RE)


def jury_verdict_approves(body: str) -> bool:
    """Whether a jury verdict's consensus approves (:data:`APPROVING_VERDICTS`, #1429).

    The same set a review verdict is read against: the chair's ``APPROVE`` / ``READY`` reach
    the comment as ``LGTM`` through :func:`keel.jury.map_verdict`. ``REQUEST_CHANGES`` (and
    ``NEEDS_INFO``, which maps onto it), ``COMMENT``, ``ABSTAIN`` — the token
    :func:`keel.jury.jury_verdict` writes when the panel produced no chair synthesis — and
    ``NO_QUORUM`` are not approvals, and neither is an unknown word or a missing line.
    """
    return jury_verdict_token(body) in APPROVING_VERDICTS


def _not_approved_message(key: str, token: str | None, head: str) -> str:
    """How a refusal names a reviewer whose standing verdict does not approve (#1426)."""
    name = _reviewer_name(key)
    if token in REQUEST_CHANGES_VERDICTS:
        return f"{name} requests changes at {head}."
    why = f"verdict {token}" if token else "no readable Verdict line"
    return f"{name} does not approve at {head} ({why})."


def _verdict_head(item: dict[str, Any], body: str) -> str:
    """The head a verdict answers for: its ``head:`` field, else the review's commit."""
    recorded = _fields(body).get("head")
    if recorded:
        return recorded
    commit_id = item.get("commit_id")
    return commit_id if isinstance(commit_id, str) and commit_id else "an unrecorded head"


def _reviewer_name(key: str) -> str:
    """A reviewer key as a refusal names it: the reviewer, or the verdict's digest."""
    kind, _, name = key.partition(":")
    return f"an unnamed reviewer (verdict {name[:12]})" if kind == "body" else name


def _pinned_to_exact_head(item: dict[str, Any], body: str, head_sha: str | None) -> bool:
    """Whether ``item`` is pinned to ``head_sha`` itself, not a covered ancestor.

    Approvals and rejections on a head the capture exemption carries forward still
    count (#1203). An insubstantial verdict there is an earlier head (#1590): a
    note, not a blocking finding. A blank head does not filter.
    """
    return _matches_head(item, body, head_sha, covered_heads=())


def _review_tally(
    items: list[dict[str, Any]],
    *,
    head_sha: str | None = None,
    covered_heads: Collection[str] = (),
    enforced: bool = True,
    pr_title: str = "",
) -> _ReviewTally:
    """Tally the trusted review verdicts that answer for ``head_sha`` (#1426).

    **A reviewer's latest verdict is their review.** Verdicts are ordered by when they
    were posted (:func:`_posted_at`, then their position), grouped by reviewer key, and
    each reviewer is judged by the last one — at the head or at a head it descends from
    by capture commits alone (``covered_heads``, #1203):

    * **It does not approve** (:func:`verdict_approves`): the reviewer is refused, with
      their stance and the head it was given at. A rejection is evidence; dropping it
      silently would let another reviewer's approval outvote it. So a reviewer who
      approved and then requested changes holds the merge.
    * **It approves**: the reviewer counts only when that latest verdict has substance
      (:func:`verdict_substance`). A thin verdict followed by a real one is accepted,
      because the later comment is the review (#926). A real one followed by a thin one
      is not: only the latest counts (#1590). A reviewer who requested changes and then
      approved counts; a thin approval cannot overturn their own substantive rejection.

    An insubstantial verdict **blocks** only when it is that latest verdict among the
    ones that answer for this head and it is pinned to the current head itself, not
    merely to a covered ancestor. A later verdict pinned to some other commit does not
    replace it and does not clear the block. An older insubstantial verdict that a
    newer one from the same reviewer answering for this head replaces, or one pinned
    to an earlier head, is a note — reported, not a finding. It does not count toward
    ``review-verdict-N`` either: substance includes the pull request title, so a
    verdict that only restates a title containing a path fails on every head (#1590).

    A verdict pinned to any other head is not read for acceptance, rejection, or
    replacement. It is still read for the note.
    """
    ordered = sorted(enumerate(items), key=lambda pair: (_posted_at(pair[1]), pair[0]))
    by_key: dict[str, list[tuple[dict[str, Any], str]]] = {}
    all_by_key: dict[str, list[tuple[dict[str, Any], str]]] = {}
    for _, item in ordered:
        if not _is_trusted_source(item, enforced=enforced):
            continue
        body = _body(item)
        if not _is_review_verdict_body(body):
            continue
        key = _reviewer_key(item, body)
        all_by_key.setdefault(key, []).append((item, body))
        if not _matches_head(item, body, head_sha, covered_heads):
            continue
        by_key.setdefault(key, []).append((item, body))
    accepted: set[str] = set()
    vendors: dict[str, str | None] = {}
    insubstantial: list[tuple[str, str]] = []
    not_approved: list[tuple[str, str | None, str]] = []
    for key, verdicts in by_key.items():
        latest_item, latest_body = verdicts[-1]
        token = review_verdict_token(latest_body)
        if token not in APPROVING_VERDICTS:
            not_approved.append((key, token, _verdict_head(latest_item, latest_body)))
            continue
        ok, reason = verdict_substance(latest_body, pr_title=pr_title)
        if ok:
            accepted.add(key)
            vendor = _fields(verdicts[0][1]).get("vendor")
            vendors[key] = vendor.lower() if vendor else None
            continue
        # ``verdicts[-1]`` is already the latest verdict that answers for this head.
        # It blocks when that verdict is pinned to the current head. A later verdict
        # on some other commit is not in ``by_key`` and cannot clear it (#1590).
        if _pinned_to_exact_head(latest_item, latest_body, head_sha):
            insubstantial.append((key, reason))
    notes: list[tuple[str, str, str]] = []
    for key, verdicts in all_by_key.items():
        answering = by_key.get(key, [])
        for item, body in verdicts:
            if not verdict_approves(body):
                continue
            ok, reason = verdict_substance(body, pr_title=pr_title)
            if ok:
                continue
            position = next(
                (index for index, (existing, _) in enumerate(answering) if existing is item),
                None,
            )
            later = position is not None and position < len(answering) - 1
            pinned = _pinned_to_exact_head(item, body, head_sha)
            # The latest verdict on the current head is a finding, not a note.
            if position is not None and not later and pinned:
                continue
            why = "replaced" if later else "earlier-head"
            notes.append((key, reason, why))
    return _ReviewTally(
        accepted=frozenset(accepted),
        vendors=vendors,
        insubstantial=tuple(insubstantial),
        not_approved=tuple(not_approved),
        notes=tuple(notes),
    )


def _review_evidence_keys_and_rejections(
    items: list[dict[str, Any]],
    *,
    head_sha: str | None = None,
    covered_heads: Collection[str] = (),
    enforced: bool = True,
    pr_title: str = "",
) -> tuple[set[str], list[tuple[str, str]]]:
    """Accepted reviewer keys, and the (key, reason) pairs refused for substance.

    Rejections are returned rather than dropped so the gate can *hold with a
    reason* — a verdict silently not counted would surface as "missing
    review-verdict-2", which sends the operator looking for a comment that is
    right there (#926). A reviewer whose standing verdict does not approve is in
    neither: :func:`_not_approved_findings` reports them (#1426).
    """
    tally = _review_tally(
        items, head_sha=head_sha, covered_heads=covered_heads, enforced=enforced, pr_title=pr_title
    )
    return set(tally.accepted), list(tally.insubstantial)


def _review_vendor_provenance(
    items: list[dict[str, Any]],
    *,
    head_sha: str | None = None,
    covered_heads: Collection[str] = (),
    enforced: bool = True,
    pr_title: str = "",
) -> dict[str, str | None]:
    """Map each accepted review-verdict reviewer-key to its declared vendor.

    The value is the lower-cased ``vendor:`` provenance for that verdict, or
    ``None`` when the verdict carries no vendor field. Keys are exactly
    :func:`_review_evidence_keys`, so duplicate reviewer-keys collapse to one
    entry (idempotent re-posts do not inflate the vendor set), and a reviewer
    whose verdict does not count — including one that only restates ``pr_title`` —
    lends the panel no vendor either (#1426, #1590).
    """
    return dict(
        _review_tally(
            items,
            head_sha=head_sha,
            covered_heads=covered_heads,
            enforced=enforced,
            pr_title=pr_title,
        ).vendors
    )


def _not_approved_findings(tally: _ReviewTally, *, enforced: bool) -> list[dict[str, Any]]:
    """One finding per reviewer whose standing verdict at the head does not approve (#1426).

    ``major`` when the gate is enforced, so a rejection **holds** the merge with its
    reviewer and head named — ``review-verdict-not-approved: alice requests changes at
    <head>`` in :func:`refusal_reason` — instead of merely not counting, where another
    reviewer's approval could make up the number. ``minor`` otherwise, mirroring the
    other content findings. ``tally`` is the one :func:`verify` built with the pull
    request title (#1590).
    """
    return [
        {
            "id": VERDICT_NOT_APPROVED_FINDING,
            "severity": "major" if enforced else "minor",
            "kind": "review",
            "message": _not_approved_message(key, token, head),
        }
        for key, token, head in sorted(tally.not_approved, key=lambda entry: entry[0])
    ]


def distinct_vendor_check(
    vendors: Sequence[str | None],
    *,
    required_count: int,
) -> dict[str, Any]:
    """Pure vendor-distinctness check over review-verdict provenance.

    ``vendors`` is one entry per accepted review verdict: the declared vendor, or
    ``None`` when the verdict carries no vendor provenance. The check passes only
    when at least ``required_count`` verdicts each declare a vendor and those
    vendors are all distinct. It fails when a required verdict is missing vendor
    provenance, or when two required verdicts share a vendor.

    Returns ``{ok, reason, duplicated, missing_provenance}``. No I/O — fully
    unit-testable. A non-positive ``required_count`` always passes (nothing to
    require).
    """
    if required_count <= 0:
        return {"ok": True, "reason": None, "duplicated": [], "missing_provenance": 0}
    present = [vendor for vendor in vendors if vendor]
    missing = len(vendors) - len(present)
    seen: set[str] = set()
    duplicated: list[str] = []
    for vendor in present:
        if vendor in seen and vendor not in duplicated:
            duplicated.append(vendor)
        seen.add(vendor)
    if len(present) < required_count:
        return {
            "ok": False,
            "reason": "missing vendor provenance on required review verdict(s)",
            "duplicated": duplicated,
            "missing_provenance": missing,
        }
    if duplicated:
        return {
            "ok": False,
            "reason": f"review verdicts share a vendor: {', '.join(sorted(duplicated))}",
            "duplicated": sorted(duplicated),
            "missing_provenance": missing,
        }
    return {"ok": True, "reason": None, "duplicated": [], "missing_provenance": missing}


def panel_vendor_check(
    vendors: Sequence[str | None],
    *,
    required_count: int,
    minimum_vendors: int,
) -> dict[str, Any]:
    """Cross-vendor check for a **jury panel**, whose size the panel sets (#1015).

    :func:`distinct_vendor_check` asks for one distinct vendor per required
    verdict, which is the right question for a bench keel staffs: keel chose the
    seats, so keel can insist each one is a different vendor. It is the wrong
    question for a panel, where the *panel* chose the seats and three ballots from
    two vendors is a legitimate cross-vendor review — the same shape
    :data:`keel.ship.MINIMUM_JURY_VENDORS` already accepts as a gating jury.

    So the panel is held to the jury's own rule instead: every required ballot
    must declare a vendor, and the ballots together must span at least
    ``minimum_vendors`` distinct ones. A whole panel from one vendor is one
    opinion N times and fails, which is precisely what the strict check would
    have caught — the relaxation is only in *how many* distinct vendors are
    demanded, never in whether provenance is required at all.

    Returns the same ``{ok, reason, duplicated, missing_provenance}`` shape as
    :func:`distinct_vendor_check`, so a caller renders one finding either way.
    """
    if required_count <= 0:
        return {"ok": True, "reason": None, "duplicated": [], "missing_provenance": 0}
    present = [vendor for vendor in vendors if vendor]
    missing = len(vendors) - len(present)
    distinct = sorted(set(present))
    duplicated = sorted({vendor for vendor in present if present.count(vendor) > 1})
    if len(present) < required_count:
        return {
            "ok": False,
            "reason": "missing vendor provenance on required review verdict(s)",
            "duplicated": duplicated,
            "missing_provenance": missing,
        }
    if len(distinct) < minimum_vendors:
        return {
            "ok": False,
            "reason": (
                f"jury panel of {len(present)} ballot(s) spans "
                f"{len(distinct)} distinct vendor(s), below the minimum of {minimum_vendors}"
            ),
            "duplicated": duplicated,
            "missing_provenance": missing,
        }
    return {"ok": True, "reason": None, "duplicated": duplicated, "missing_provenance": missing}


def _label_values(labels: Sequence[str] | None, prefix: str) -> list[str]:
    """Lower-cased values of every ``<prefix><value>`` label, blanks dropped."""
    values: list[str] = []
    for label in labels or ():
        if not isinstance(label, str) or not label.startswith(prefix):
            continue
        value = label[len(prefix) :].strip().lower()
        if value:
            values.append(value)
    return values


def agent_label_vendors(labels: Sequence[str] | None) -> list[str]:
    """Return the lower-cased vendor slugs from every ``agent:<vendor>`` label.

    A blank vendor (a bare ``agent:`` label) is ignored. Order is preserved and
    duplicates are kept so callers can reason about the raw label set; this is a
    pure helper with no I/O.
    """
    return _label_values(labels, AGENT_LABEL_PREFIX)


def model_label_bases(labels: Sequence[str] | None) -> list[str]:
    """Return the lower-cased base slugs from every ``model:<base>`` label.

    The mirror of :func:`agent_label_vendors` for the second half of keel's
    attribution vocabulary. Same conventions: blanks dropped, order and duplicates
    preserved, no I/O.
    """
    return _label_values(labels, MODEL_LABEL_PREFIX)


def ledger_implementer(ledger_record: dict[str, Any] | None) -> str | None:
    """Return the raw ``actors.implementer`` string from a ship_run record, or ``None``.

    The full ``vendor`` / ``vendor:model`` value, not just the vendor half — the
    vocabulary check needs the model too. Blank/absent reads as ``None``. Pure.
    """
    if not isinstance(ledger_record, dict):
        return None
    actors = ledger_record.get("actors")
    implementer = actors.get("implementer") if isinstance(actors, dict) else None
    if not isinstance(implementer, str) or not implementer.strip():
        return None
    return implementer.strip()


def ledger_implementer_vendor(ledger_record: dict[str, Any] | None) -> str | None:
    """Return the implementer's vendor slug from a ship_run ``ledger_record``.

    The ledger stores the effective implementer as a codename or ``vendor:model``
    string under ``actors.implementer``; the vendor is the part before the first
    ``:``. Returns ``None`` when no record, no implementer, or a blank implementer
    is recorded so the cross-check can degrade to presence-only. Pure — no I/O.
    """
    implementer = ledger_implementer(ledger_record)
    if implementer is None:
        return None
    vendor, _ = agents.split_delegate(implementer)
    vendor = vendor.strip().lower()
    return vendor or None


def attribution_check(
    labels: Sequence[str] | None,
    *,
    implementer_vendor: str | None = None,
) -> dict[str, Any]:
    """Pure attribution-label check over a PR's labels and the ledger implementer.

    Two layers, both fail-closed only on a real contradiction:

    * **Presence** — at least one non-blank ``agent:<vendor>`` label must exist.
      Missing one is a ``missing-label`` finding.
    * **Cross-check** — when ``implementer_vendor`` is known (a ship_run record
      recorded an implementer), one of the PR's ``agent:*`` vendors must match it.
      A mismatch is a ``vendor-mismatch`` finding. When ``implementer_vendor`` is
      ``None`` (no record / no implementer) only the presence layer runs, so PRs
      that predate attribution recording are not broken.

    Returns ``{ok, reason, label_vendors, implementer_vendor}``. No I/O.
    """
    label_vendors = agent_label_vendors(labels)
    implementer = implementer_vendor.strip().lower() if implementer_vendor else None
    if not label_vendors:
        return {
            "ok": False,
            "reason": "missing-label",
            "label_vendors": label_vendors,
            "implementer_vendor": implementer,
        }
    if implementer is not None and implementer not in label_vendors:
        return {
            "ok": False,
            "reason": "vendor-mismatch",
            "label_vendors": label_vendors,
            "implementer_vendor": implementer,
        }
    return {
        "ok": True,
        "reason": None,
        "label_vendors": label_vendors,
        "implementer_vendor": implementer,
    }


def attribution_fix_command(
    pr: int | str,
    *,
    need_agent: bool,
    need_model: bool,
    implementer: str | None = None,
) -> str:
    """The exact ``gh pr edit`` command that supplies the missing attribution labels (#1504).

    Only the missing halves are added, so running it never stacks a second ``agent:*`` on a
    PR that already has one. When the implementer is known (``vendor`` or ``vendor:model``)
    the real labels from :func:`keel.agents.attribution_from_implementer` are written;
    otherwise a quoted ``'agent:<vendor>'`` / ``'model:<base>'`` placeholder stands in
    (``keel attribution`` prints the real values). Pure.
    """
    known = agents.attribution_from_implementer(implementer) or {}
    parts = ["gh", "pr", "edit", str(pr)]
    # Quoted: an unquoted `agent:<vendor>` is a shell redirection and the line would not run.
    if need_agent:
        label = known.get("agent_label") or f"{AGENT_LABEL_PREFIX}<vendor>"
        parts += ["--add-label", shlex.quote(label)]
    if need_model:
        label = known.get("model_label") or f"{MODEL_LABEL_PREFIX}<base>"
        parts += ["--add-label", shlex.quote(label)]
    return " ".join(parts)


def early_attribution_check(
    labels: Sequence[str] | None,
    *,
    pr: int | str,
    implementer: str | None = None,
) -> dict[str, Any]:
    """Attribution check run by ``keel review`` / ``keel ship`` before CI is awaited (#1504).

    The same presence rule :func:`attribution_check` applies at ``evidence-verify`` /
    ``keel merge`` (an ``agent:<vendor>`` label), moved to where the operator can still
    cheaply fix it. The vendor cross-check is deliberately **not** repeated: it needs the
    ledger record, which only the merge gate holds.

    A missing ``agent:`` label is an ``error`` (the caller refuses). A missing ``model:``
    label is only a ``warning``: ``keel attribution`` itself writes no ``model:`` label when
    the implementer ran without a recorded model, so refusing would break PRs keel
    produced. Returns ``{ok, errors, warnings, fix_command}``; ``fix_command`` is ``None``
    when nothing is missing. No I/O.
    """
    need_agent = not agent_label_vendors(labels)
    need_model = not model_label_bases(labels)
    errors: list[str] = []
    warnings: list[str] = []
    if need_agent:
        errors.append("PR is missing a mandatory agent:<vendor> attribution label.")
    if need_model:
        warnings.append("PR has no model:<base> attribution label.")
    fix = (
        attribution_fix_command(
            pr, need_agent=need_agent, need_model=need_model, implementer=implementer
        )
        if need_agent or need_model
        else None
    )
    return {"ok": not errors, "errors": errors, "warnings": warnings, "fix_command": fix}


def attribution_vocabulary_check(
    labels: Sequence[str] | None,
    *,
    implementer: str | None,
) -> dict[str, Any]:
    """Check a PR's attribution labels against keel's own vocabulary (#1013).

    :func:`attribution_check` compares the label's *vendor* with the ledger's
    *vendor*. That is a comparison of two hand-written strings: when the host wrote
    ``agent:gemini`` on the PR **and** ``gemini:gemini-3.8-flash-high`` into the
    ledger, the two agreed and the gate passed — while keel's own vocabulary for that
    run is ``agent:agy`` / ``model:gemini-3``. This check closes that hole by deriving
    the expected labels from :func:`keel.agents.attribution` instead of comparing the
    prose to itself.

    Only labels the PR actually carries are judged: a missing ``agent:`` label is
    :func:`attribution_check`'s ``missing-label`` finding and is not repeated here,
    and a ledger implementer with no model (``claude``) yields no expected
    ``model:`` label, so ``model:`` labels are left alone in that case.

    Returns ``{ok, checked, reason, expected, actual, implementer}``. ``checked`` is
    ``False`` when there was nothing to compare against — no ledger record, no
    recorded implementer — so a caller can tell "agrees" from "could not tell".
    Pure — no I/O.
    """
    expected = agents.attribution_from_implementer(implementer)
    actual = {
        "agent_labels": agent_label_vendors(labels),
        "model_labels": model_label_bases(labels),
    }
    if expected is None:
        return {
            "ok": True,
            "checked": False,
            "reason": "no-implementer",
            "expected": None,
            "actual": actual,
            "implementer": None,
        }
    recorded = implementer.strip() if isinstance(implementer, str) else None
    result = {
        "ok": True,
        "checked": True,
        "reason": None,
        "expected": dict(expected),
        "actual": actual,
        "implementer": recorded,
    }
    expected_agent = expected["agent_label"][len(AGENT_LABEL_PREFIX) :]
    expected_model = expected["model_label"]
    if actual["agent_labels"] and expected_agent not in actual["agent_labels"]:
        result["ok"] = False
        result["reason"] = "agent-label"
        return result
    if expected_model is not None:
        base = expected_model[len(MODEL_LABEL_PREFIX) :]
        if actual["model_labels"] and base not in actual["model_labels"]:
            result["ok"] = False
            result["reason"] = "model-label"
    return result


def _attribution_vocabulary_finding(
    *,
    pr_labels: Sequence[str] | None,
    enforced: bool,
    ledger_record: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Return the blocking ``attribution-vocabulary`` finding, or ``None``.

    Skips — never fails — when the gate is inactive, when labels were not fetched, or
    when no ledger record named an implementer: the check needs a recorded implementer
    to derive the expected labels from, and refusing a PR because keel could not read
    its own ledger would be a fail-closed rule with nothing behind it.
    """
    if not enforced or pr_labels is None:
        return None
    result = attribution_vocabulary_check(
        pr_labels,
        implementer=ledger_implementer(ledger_record),
    )
    if result["ok"]:
        return None
    expected = result["expected"]
    labels = ", ".join(
        label for label in (expected["agent_label"], expected["model_label"]) if label
    )
    observed = ", ".join(
        [
            *(f"{AGENT_LABEL_PREFIX}{value}" for value in result["actual"]["agent_labels"]),
            *(f"{MODEL_LABEL_PREFIX}{value}" for value in result["actual"]["model_labels"]),
        ]
    )
    return {
        "id": "attribution-vocabulary",
        "severity": "major",
        "kind": "attribution",
        "message": (
            f"PR attribution labels ({observed}) are not keel's vocabulary for ledger "
            f"implementer {result['implementer']!r}. Expected: {labels}. "
            "Obtain labels from `keel attribution` instead of composing them by hand."
        ),
    }


def _unarmed_finding(
    *,
    enforced: bool,
    dry_run: bool,
    require_armed: bool,
    waived: bool,
) -> dict[str, Any] | None:
    """Return a blocking finding when the gate was never armed, else ``None``.

    Opt-in via ``require_armed`` so existing callers keep today's behavior. An
    unarmed gate derives no requirements, so without this the report passes
    having verified nothing — indistinguishable from a genuine pass. Skipped
    under ``dry_run``, where producing no evidence is the expected outcome, and
    when ``waived``: an operator disarming the gate on purpose is the sanctioned
    way out, and the whole point is to separate that from arming by accident.
    """
    if not require_armed or dry_run or enforced or waived:
        return None
    return {
        "id": "gate-unarmed",
        "severity": "major",
        "kind": "arming",
        "message": (
            "Evidence gate is not armed, so no requirements were checked. Arm it via ship "
            "provenance (the keel.ship-provenance.v1 comment a live run posts on its PR, a "
            "ship branch, a posted review verdict, the ship-run ledger, or the gate label), "
            "or disarm deliberately with the operator waiver label."
        ),
    }


def _attribution_finding(
    *,
    pr_labels: Sequence[str] | None,
    enforced: bool,
    ledger_record: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Return a blocking attribution finding when the gate is active, else ``None``.

    Only runs when the evidence gate is active (``enforced``) *and* PR labels were
    actually fetched (``pr_labels is not None``): the presence check is cheap and
    default-on, while the vendor cross-check engages only when the ledger recorded
    an implementer vendor. Degrades gracefully — labels not available skips the
    check entirely, no record means presence-only, and a gate-inactive run skips
    the check (back-compat with callers that never pass labels).
    """
    if not enforced or pr_labels is None:
        return None
    implementer_vendor = ledger_implementer_vendor(ledger_record)
    result = attribution_check(pr_labels, implementer_vendor=implementer_vendor)
    if result["ok"]:
        return None
    if result["reason"] == "missing-label":
        message = "PR is missing a mandatory agent:<vendor> attribution label."
    else:
        message = (
            "PR agent:<vendor> attribution "
            f"({', '.join(result['label_vendors'])}) does not match the ship_run "
            f"ledger implementer vendor ({result['implementer_vendor']})."
        )
    return {
        "id": "attribution-label",
        "severity": "major",
        "kind": "attribution",
        "message": message,
    }


def _attribution_model_finding(
    *,
    pr_labels: Sequence[str] | None,
    enforced: bool,
) -> dict[str, Any] | None:
    """Return the advisory ``attribution-model-label`` finding, or ``None`` (#1504).

    ``minor``, never blocking: a missing ``model:<base>`` label was never flagged before,
    and keel's own attribution writes none for an implementer with no recorded model, so
    making it blocking would fail PRs that carry exactly what keel produced. Same gating as
    :func:`_attribution_finding`: only when the gate is enforced and labels were fetched.
    """
    if not enforced or pr_labels is None or model_label_bases(pr_labels):
        return None
    return {
        "id": "attribution-model-label",
        "severity": "minor",
        "kind": "attribution",
        "message": (
            "PR has no model:<base> attribution label; add one "
            "(`keel attribution --vendor <vendor> --model <model>` prints it)."
        ),
    }


#: A file named without its directory — ``evidence.py``, ``CHANGELOG.md``.
#:
#: The path anchors read *any* one-to-five-character extension, because a
#: directory has already proved the token is a path. With no directory nothing
#: is left to carry that proof: ``Node.js``, ``Next.js``, ``Vue.js`` and
#: ``D3.js`` are spelled exactly like ``evidence.py``, and in prose a product
#: is named far more often than a bare file is. Listing the extension cannot
#: separate them — ``.js`` is a real source extension, and dropping it would
#: refuse real reviews to refuse four product names — so this form does not
#: anchor a verdict by itself. It *corroborates*:
#: see :data:`_VERDICT_CORROBORATORS`.
_VERDICT_SOURCE_FILE = re.compile(
    r"\b[\w-]+\.(?:py|pyi|md|rst|txt|ya?ml|toml|json|cfg|ini|lock"
    r"|sh|js|mjs|cjs|ts|tsx|jsx|rb|go|rs|css|html?|svg|sql)\b"
)

#: ``module.symbol`` / ``Class.method`` — the dotted identifier a review writes
#: for something it is not calling (#1106), read only when the token carries a
#: mark prose does not use: an underscore, an internal capital, a run of
#: capitals, or a capitalised segment.
#:
#: **A dot is not evidence, and neither is a capital.** Requiring the mark
#: stops ``github.com`` and ``pypi.org``. It does not stop ``GitHub.com``,
#: ``GitLab.com``, ``OpenAI.com`` or ``SourceForge.net``, because a capitalised
#: first segment is precisely the mark ``Config.parse`` carries — the two are
#: one shape, and no sixth character class tells them apart. That is why this
#: form corroborates rather than anchors (:data:`_VERDICT_CORROBORATORS`): the
#: alternative was a list of hostnames to refuse, which cannot be finished,
#: because anyone can register the next one.
#:
#: Both sides of the dot still need two characters, so "e.g." and "i.e." are not
#: identifiers whatever else they carry.
_VERDICT_DOTTED_SYMBOL = re.compile(
    r"\b(?=[\w.]*(?:_|[a-z0-9][A-Z]|[A-Z]{2}|[A-Z][a-z]))"
    r"[A-Za-z_]\w+(?:\.[A-Za-z_]\w+)+"
)

#: A **bare** identifier: ``cache_key``, ``_prompt_mode``, ``__post_init__``.
#:
#: **The joining underscore is the whole rule** — two lowercase alphanumeric
#: segments with an underscore between them. Lowercase deliberately: `My_Thing`
#: is prose with a connector, and CamelCase is read only when dotted or
#: backticked, for the reason :data:`_VERDICT_DOTTED_SYMBOL` gives.
#:
#: Underscores that merely wrap a name are
#: decoration, so a lone ``_private`` or ``__dunder__`` is *not* read; it is
#: ``post_init`` inside ``__post_init__`` that matches.
#:
#: The joining underscore is a mark English prose and product names do not use,
#: and it is the only lexical difference between a symbol and a capitalised
#: noun: ``GitHub`` and ``GitLab`` are CamelCase in exactly the way
#: ``JuryConfig`` is, so reading CamelCase let "The GitHub and GitLab side of
#: this is unchanged" clear a floor of two while naming nothing in the change.
#: No pattern separates those two, and a list of product names to refuse would
#: need a new entry every time a reviewer mentions a new product. CamelCase
#: symbols are still read everywhere they are written with a dot or in
#: backticks, which is how a class is normally named.
_VERDICT_BARE_IDENTIFIER = re.compile(r"\b_*[a-z0-9]+(?:_[a-z0-9]+)+_*\b")

#: A concrete thing a review can point at, on its own — a ``path:line``, a
#: path, a backticked symbol, or a called identifier. Presence of *structure*,
#: never a judgement about whether the review was good — the same line
#: ai-jury's ``emitted_findings_block()`` draws.
#:
#: What these four have and :data:`_VERDICT_CORROBORATORS` do not is that the
#: **punctuation is the author pointing**. Backticks, a directory separator, a
#: ``:42`` and a ``()`` are marks a reviewer types deliberately at a thing;
#: none of them appear around a product name in ordinary prose. A bare dotted
#: token is just a token with a dot in it.
_VERDICT_ANCHORS = re.compile(
    r"[\w./-]+\.[A-Za-z0-9]{1,5}:\d+|"  # path/to/file.py:42
    r"[\w-]+/[\w./-]+\.[A-Za-z0-9]{1,5}\b|"  # src/keel/thing.py
    r"`[^`\n]{2,}`|"  # `a_symbol`, `--a-flag`
    r"\b\w+\.\w+\(\)"  # module.function()
)

#: The unbackticked forms — a bare filename, a bare dotted token, a bare
#: identifier — each of which is *also* how something that is not a symbol gets
#: written. Two of them anchor a verdict; one does not (#1106).
#:
#: **This is a shape, not a lexicon, and that is the point.** Three rounds of
#: widening the anchor set were each undone by a token that is not a symbol:
#: ``claude.ai`` in a tool footer, ``GitHub``/``GitLab`` as bare CamelCase,
#: then ``Node.js`` and ``GitHub.com``. Every one was answered by refining a
#: character class, and every refinement admitted the next such token, because
#: ``Node.js`` and ``evidence.py`` are the same shape and so are ``GitHub.com``
#: and ``Config.parse``. No character class ends that sequence and no blocklist
#: of products or hostnames can be finished. What separates a review from a
#: mention is not the spelling of one token but how many the verdict has: prose
#: mentions a product in passing; a review that walked the change names more
#: than one thing. A clause that says an act of review happened
#: (:data:`_VERDICT_CHECKED_CLAUSE`) is the one exception, and only for
#: "checked": see there for why the other verbs could not be given the same
#: latitude, and why judging their object by this same test made the branch
#: inert.
#:
#: Measured over every verdict posted across keel and ai-jury: corroboration
#: refuses all four ``*.js`` product names and all four capitalised hostnames,
#: costs 30 of the 141 verdicts #1106 recovered — 22 of those 30 being the
#: default template's "Scope reviewed:" line with a single token dropped into
#: it — and regresses nothing that passed before #1106. Dropping the two bare
#: forms outright instead, the fallback, refuses the same eight strings but
#: keeps only 98 of the 141 and loses a review naming ``evidence.py`` and
#: ``contracts.py``, which is a review.
_VERDICT_CORROBORATORS = (
    _VERDICT_SOURCE_FILE,  # evidence.py, CHANGELOG.md
    _VERDICT_DOTTED_SYMBOL,  # cache.cache_key, JuryConfig.__post_init__
    _VERDICT_BARE_IDENTIFIER,  # collect_static_hints, _prompt_mode
)

#: How many distinct corroborating tokens stand in for an anchor. At one, the
#: corpus says the rule readmits 22 of the 75 ``Reviewed <title>: <affirmation>``
#: rubber stamps #926 is named for; at two it admits none of them.
_VERDICT_CORROBORATION_FLOOR = 2

#: What may sit between an act-of-review verb and its object: an optional colon,
#: and an optional break onto a bullet, because "Checked:\n- …" is the same
#: clause with a list under it and refusing it was punctuation pedantry (#1106).
#: Layout only — it says nothing about what the object has to be.
_VERDICT_CLAUSE_TAIL = r"[ \t]*:?[ \t]*(?:\r?\n[ \t]*[-*][ \t]*)?"

#: One sentence's worth of characters. A sentence ends at `.!?;` or an ellipsis
#: **followed by space or line end** — a period inside `evidence.py` is not a
#: sentence end, and the filename has to survive inside an object, so "Checked
#: evidence.py and contracts.py" is no longer truncated at the first dot —
#: the punctuation pedantry this change is about. Only
#: :data:`_VERDICT_CHECKED_CLAUSE` reads this; the second clause that did was
#: removed with the verb widening.
_VERDICT_SENTENCE = r"(?:[^.!?;\u2026\n]|[.!?;\u2026](?!\s|$))"

#: The escape hatch the issue insists on: a genuinely clean review must stay
#: expressible. "Checked X, Y and Z; found nothing" is a real review outcome and
#: must not be forced to invent an anchor. Its object stays free-form, as it has
#: been since #926: 35 verdicts in the corpus pass on this clause and nothing
#: else, saying things like "Checked the formula syntax, the version URL and the
#: checksum placeholder" — English objects, naming no symbol.
#:
#: The object now ends at a *sentence* rather than at any period, which is a
#: change from `[^.\n]{8,}`: it buys a filename, since `evidence.py` no longer
#: truncates to `evidence`, and it costs a trailing `;`, `!` or `?` clause —
#: "Checked config; found nothing of concern in the rest" passes on `main` and
#: is refused here. No verdict in the 1,421 measured is written that way, which
#: is why the corpus shows no regression; that is a weaker claim than "takes
#: nothing away" and is the one the evidence supports.
#:
#: **#1106 tried to widen this to traced/read/ran/inspected/verified and the
#: widening turned out inert.** Those verbs could not keep a free-form object —
#: "Read the whole diff and everything looks correct" is the #926 receipt with a
#: synonym at the front — so their object was made to name something. But
#: "names something" is the same test the whole prose already takes, and the
#: object is part of the prose, so a verdict that satisfied the clause had
#: always satisfied the anchor check first: across 1,421 verdicts the branch
#: decided **zero** of them. Dead code with a docstring explaining what it did
#: is worse than neither, so it is gone. Widening the vocabulary needs the
#: object to be judged by something other than the prose test, which #1106 did
#: not find.
_VERDICT_CHECKED_CLAUSE = re.compile(
    rf"\bchecked\b{_VERDICT_CLAUSE_TAIL}{_VERDICT_SENTENCE}{{8,}}", re.IGNORECASE
)

#: Below this share of novel words, the prose is the PR title said again. The
#: observed shape was `Reviewed <title>: <generic affirmation>` — 75 of 75
#: verdicts across 25 PRs (#926).
_VERDICT_NOVELTY_FLOOR = 0.35

_WORD = re.compile(r"[a-z0-9]+")


def _verdict_prose(body: str) -> str:
    """The verdict's own words: header block, marker line and HTML comments removed.

    The marker is matched as a *whole line*, never as a substring. It is rendered
    on its own bare line, so the header slice above has already dropped it; a
    substring test therefore only ever reached prose that *quotes* the marker,
    and deleted it. That cost the review of #1119 its entire scope — a
    1,700-character line naming four files was dropped because it named the
    marker it was documenting, and the verdict was then refused for naming
    nothing (#1120).

    This is the rule :func:`marker_in_header` already states earlier in this
    module: a marker below the header is prose, and ``MARKER in body`` cannot
    tell the two apart (#1026). This function was the one place that substring
    test survived.
    """
    lines = body.splitlines()
    start = 0
    for index, raw in enumerate(lines):
        if not raw.strip():
            start = index + 1
            break
    kept = [
        line
        for line in lines[start:]
        if line.strip()
        and not line.strip().startswith("<!--")
        and line.strip() != REVIEW_VERDICT_MARKER
    ]
    return "\n".join(kept)


def _verdict_corroborators(text: str) -> set[str]:
    """The distinct unbackticked tokens in ``text``, counting each one once.

    A written token is one piece of evidence however many patterns read it:
    ``cache.cache_key`` is matched by :data:`_VERDICT_DOTTED_SYMBOL` whole and by
    :data:`_VERDICT_BARE_IDENTIFIER` as its second half, and counting it twice
    would let one token clear a floor that exists to require two. Matches
    contained inside a longer match are therefore dropped, and what survives is
    deduplicated by text, so a reviewer who names ``evidence.py`` three times has
    still named one file.
    """
    spans = sorted(
        (
            (match.start(), match.end(), match.group(0))
            for pattern in _VERDICT_CORROBORATORS
            for match in pattern.finditer(text)
        ),
        key=lambda span: (span[0], -span[1]),
    )
    kept: list[tuple[int, int, str]] = []
    for span in spans:
        if any(span[0] >= start and span[1] <= end for start, end, _ in kept):
            continue
        kept.append(span)
    return {token for _, _, token in kept}


def _review_act_clause(prose: str) -> bool:
    """Whether ``prose`` says an act of review was performed on something."""
    return bool(_VERDICT_CHECKED_CLAUSE.search(prose))


def verdict_substance(body: str, *, pr_title: str = "") -> tuple[bool, str]:
    """Whether a verdict engages with the diff at all. ``(ok, reason)``.

    The evidence gate verified that verdicts *exist* with the right marker, head
    SHA and distinct reviewer ids — never that any of them looked at anything. A
    verdict engaging with nothing was indistinguishable from one that caught a
    blocker, and the record showed what that permits: 75 of 75 verdicts `pass`,
    all opening `Reviewed <PR title>: <affirmation>`, across 25 PRs that produced
    no review-driven commit between them (#926).

    Two mechanical requirements, both content-agnostic beyond structure:

    * **An anchor.** A ``path:line``, a path, a backticked symbol or a called
      identifier, whose punctuation is the author pointing — or, lacking one,
      two distinct unbackticked tokens, because ``Node.js`` and ``evidence.py``
      are one shape and only the count separates a mention from a review — or
      an act-of-review clause naming what was looked at, because a genuinely
      clean review must stay expressible and forcing it to invent a file
      reference would make the check worse than nothing.
    * **Novelty against the title.** Prose that is substantially the PR title
      restated is the observed shape, and it survives the anchor test whenever
      the title happens to contain a path.

    The two are independent on purpose, and that is what lets the anchor set be
    generous (#1106). An anchor asks whether the reviewer pointed at anything;
    the novelty floor asks whether the prose is the title said again. A verdict
    that names a symbol *and* is otherwise the title restated fails the second
    check, so widening the first cannot readmit the #926 shape by itself.

    This says nothing about whether a review was *good*. It cannot, and trying
    would make the gate a critic. It distinguishes a review from a receipt.
    """
    prose = _verdict_prose(body)
    if not prose.strip():
        return False, "verdict has no prose beyond its header"

    # ⚡ Bolt Optimization: Use combined compiled regex instead of generator overhead
    anchored = bool(_VERDICT_ANCHORS.search(prose)) or (
        len(_verdict_corroborators(prose)) >= _VERDICT_CORROBORATION_FLOOR
    )
    if not anchored and not _review_act_clause(prose):
        return False, (
            "verdict names nothing concrete — no file, line, symbol, no two "
            "of a filename/dotted name/identifier, and no 'checked …' clause, "
            "so it cannot be told apart from a receipt"
        )

    title_words = set(_WORD.findall(pr_title.lower()))
    prose_words = _WORD.findall(prose.lower())
    if title_words and prose_words:
        novel = [word for word in prose_words if word not in title_words]
        if len(novel) / len(prose_words) < _VERDICT_NOVELTY_FLOOR:
            return False, "verdict is substantially the pull request title restated"
    return True, ""


def _reviewer_key(item: dict[str, Any], body: str) -> str:
    fields = _fields(body)
    reviewer = fields.get("reviewer")
    if reviewer:
        return f"reviewer:{reviewer.lower()}"
    user = item.get("user")
    if isinstance(user, dict) and isinstance(user.get("login"), str) and user["login"]:
        return f"user:{user['login'].lower()}"
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    return f"body:{digest}"


def _matches_head(
    item: dict[str, Any],
    body: str,
    head_sha: str | None,
    covered_heads: Collection[str] = (),
) -> bool:
    """Does this comment answer for ``head_sha``? A blank head means *do not filter*.

    **Deliberately not :func:`keel.juryavail.is_pinnable_head`'s rule, and the difference
    is worth stating** (#1068). This one filters *evidence items* inside a gate that, with
    no head resolved, is head-agnostic from end to end — every review verdict counts, so
    holding jury verdicts alone to a head nobody knows would refuse a gate the rest of
    which is already unfiltered. Nothing reached through here removes a requirement:
    :func:`_review_evidence_keys` and :func:`_review_vendor_provenance` count verdicts
    towards one, and :func:`jury_panel_size` feeds ``max(declared, minimum_vendors)``, so a
    stale ``panelists:`` can only ever raise the bar.

    :func:`jury_participating_vendors` was the exception, and #1069 closed it rather than
    changing this predicate: its count *can* downgrade a gating jury to advisory (#1015), so
    it now asks :func:`keel.juryavail.is_pinnable_head` for itself before it reads anything.
    Its head rule is its own, for the reason a pin's is — it removes a requirement — and the
    two readers that do not remove one keep this reading. That is the whole distinction
    between the three panel-shaped readers layered here, and it is a property of what each
    one's answer can *do*, not of where it is read from.

    A *pin* is the case that cannot use this reading, because it does remove requirements —
    it takes ``review-verdict-1..3`` off the required set entirely. So the pin
    (:func:`keel.juryavail.pin`, read by :func:`keel.cli._shipped_jury_availability`)
    refuses a blank head before :func:`panel_verdict_posted` is asked at all, rather than
    this predicate changing under the surfaces that need the permissive one.
    """
    if not head_sha:
        return True
    # **A head the current one descends from by capture commits alone** answers for it
    # too (#1203). The learning is the pull request's last commit, written after review
    # and before the merge, so every verdict would otherwise be pinned to a head the
    # branch has already moved past. `covered_heads` is never filled from a comment or an
    # argument an agent supplies: its only producer is `capture.capture_only_descent`,
    # which holds each commit in between to one parent, the landing marker, and exactly
    # one path inside the configured sink — so what it admits is a lesson, never code.
    accepted = {head_sha, *covered_heads}
    fields = _fields(body)
    recorded = fields.get("head")
    if recorded:
        return recorded in accepted
    commit_id = item.get("commit_id")
    return isinstance(commit_id, str) and commit_id in accepted


def _fields(body: str) -> dict[str, str]:
    """Parse the header block at the top of a verdict comment, and only that.

    Scanning stops at the first line that is not part of a header block —
    whether or not a header has been seen yet. #868's second requirement said so
    and only the first shipped: the earlier version `continue`d past prose and
    blank lines until it found something header-shaped, so fields could be
    harvested from anywhere in a comment (#932):

        "Some prose line here.\\n\\nhead: 0000000\\nvendor: spoofed\\n"
        -> {'head': '0000000', 'vendor': 'spoofed'}

    Reachable through :func:`_reviewer_key`, which calls this with no marker
    requirement, so a comment whose *prose* contains ``reviewer: someone`` was
    keyed to that reviewer. Narrow — it needs a trusted author — and not a live
    hole, but it is the residual of the class #868 named, and stopping costs the
    real comment format nothing: a verdict's header is its first block.
    """
    fields: dict[str, str] = {}
    started = False

    for raw_line in (body or "").splitlines():
        line = raw_line.strip()
        if not line:
            # Leading blank lines are skipped, not treated as the end: a comment
            # body routinely begins with a newline, and breaking there would
            # reject legitimate verdicts. Once the block has started, a blank
            # line ends it — that is the boundary #868 asked for.
            if started:
                break
            continue
        started = True
        # A marker-only line is the artifact's own header, not a field: skip it and
        # keep reading. A line that merely *mentions* a marker is prose, and prose
        # ends the block — the #932 boundary this parser exists to hold.
        if (
            line.startswith("<!--") and line.endswith("-->")
        ) or _CLASSIFICATION_MARKERS_SET.issuperset(line.split()):
            continue
        match = _FIELD_RE.match(line)
        if match:
            key = match.group("key").lower()
            if key not in fields:
                fields[key] = match.group("value")
        elif not _HEADER_LINE_RE.match(line):
            break
    return fields


def _is_review_verdict_body(body: str) -> bool:
    """Whether ``body`` is a review verdict, decided by its header alone (#1026).

    The jury and closure exclusions are no longer separate substring tests:
    :func:`marker_in_header` yields at most one marker, so a body anchored to the
    jury or closure marker simply is not a review verdict, and a review verdict
    that *mentions* either one in its prose still is.
    """
    if _is_ship_assessment(body):
        return False
    return marker_in_header(body) == REVIEW_VERDICT_MARKER


def _has_trusted_review_marker(items: list[dict[str, Any]]) -> bool:
    return any(
        _is_trusted_source(item, enforced=True)
        and marker_in_header(_body(item)) == REVIEW_VERDICT_MARKER
        for item in items
    )


def jury_participating_vendors(
    pr_comments: list[dict[str, Any]] | None = None,
    pr_reviews: list[dict[str, Any]] | None = None,
    *,
    head_sha: str | None = None,
    covered_heads: Collection[str] = (),
    enforced: bool = True,
) -> int | None:
    """Return the panel size declared by a posted jury verdict, or ``None``.

    Reads the ``vendors: <N>`` field from a trusted, head-bound
    ``keel.jury-verdict.v1`` comment. This is how the participating-vendor count
    reaches a CI evidence check: the run ledger and the jury artifact both live
    under the gitignored ``.keel/state/``, so a hosted runner cannot read either,
    but PR comments are always visible.

    ``None`` means "not declared" — no jury verdict posted, or one that predates
    the field — and leaves the jury mode untouched rather than assuming a short
    panel. Only a verdict that actually states the count may relax the gate.

    When several verdicts qualify, the largest declared count wins: a re-post
    correcting an earlier partial run should not be capped by the stale one.

    **This one reader is held to an exact head, and its two siblings are not** (#1069).
    Alone among the three panel-shaped readers here, this count can *remove* a
    requirement: below ``jury.min_vendors`` it downgrades a gating jury to advisory
    (:func:`keel.ship.resolve_jury`), which drops ``jury-verdict`` from the required
    evidence entirely. So it asks :func:`keel.juryavail.is_pinnable_head` — the same
    blank-head predicate the panel pins ask — before it reads a comment at all, and a
    run that resolved no head declares nothing rather than inheriting the last verdict
    on the pull request. Without the guard, `keel evidence-verify` run offline with no
    ``--head-sha`` (its documented default) read a ``vendors: 1`` verdict posted against
    an earlier head as this head's and relaxed the gate: a requirement removed by
    evidence nobody re-checked. A *mismatched* head was already refused, by
    :func:`_matches_head` — that predicate is exact once a head is known, and permissive
    only when none is — so the guard closes the blank-head half and nothing else.

    :func:`jury_panel_size` and :func:`panel_verdict_posted` deliberately keep the
    permissive reading, because neither can relax anything: the first feeds
    ``max(declared, minimum_vendors)`` and can only raise the bar, and the second is
    already refused on a blank head by its caller, which owns the pin order.
    """
    if not juryavail.is_pinnable_head(head_sha):
        return None
    counts = [
        parsed
        for item in [*(pr_comments or []), *(pr_reviews or [])]
        if _is_jury_verdict(item, head_sha=head_sha, covered_heads=covered_heads, enforced=enforced)
        if (parsed := _parse_vendor_count(_fields(_body(item)).get("vendors"))) is not None
    ]
    return max(counts) if counts else None


def jury_panel_size(
    pr_comments: list[dict[str, Any]] | None = None,
    pr_reviews: list[dict[str, Any]] | None = None,
    *,
    head_sha: str | None = None,
    covered_heads: Collection[str] = (),
    enforced: bool = True,
) -> int | None:
    """Return the panel size declared by a posted jury verdict, or ``None`` (#1015).

    Reads the ``panelists: <N>`` field off the same comment
    :func:`jury_participating_vendors` reads ``vendors:`` from, and for the same
    reason: when the jury **is** the review panel, the number of ballots is the
    reviewer count the evidence gate must require, and a hosted runner can read
    it from nowhere else.

    ``None`` means "not declared", which leaves the gate on the contract's floor
    rather than requiring nothing. The largest declared count wins, so a re-post
    that completes a partial panel raises the requirement instead of being capped
    by the stale verdict — the direction that fails closed.

    **It does not share that sibling's head rule, and the asymmetry is deliberate**
    (#1069). This count reaches :func:`keel.ship._jury_panel_size`, which answers
    ``max(declared, minimum_vendors)`` — so a stale or blank-head ``panelists:`` can
    only ever *raise* what the tier owes, never remove a requirement. Holding it to an
    exact head would refuse a bar-raising reading inside a gate whose other half, with
    no head resolved, is already unfiltered (:func:`_matches_head`). ``vendors:`` is the
    one that can relax, so ``vendors:`` is the one that is pinned.
    """
    counts = [
        parsed
        for item in [*(pr_comments or []), *(pr_reviews or [])]
        if _is_jury_verdict(item, head_sha=head_sha, covered_heads=covered_heads, enforced=enforced)
        if (parsed := _parse_vendor_count(_fields(_body(item)).get("panelists"))) is not None
    ]
    return max(counts) if counts else None


def panel_verdict_posted(
    pr_comments: list[dict[str, Any]] | None = None,
    pr_reviews: list[dict[str, Any]] | None = None,
    *,
    head_sha: str | None = None,
    covered_heads: Collection[str] = (),
    enforced: bool = True,
) -> bool:
    """Is a head-pinned jury verdict already on this pull request? (#1066)

    Proof that the panel *sat*, from the one place a bare CI runner can read it: the run
    ledger and the jury artifact both live under the gitignored ``.keel/state/``, while PR
    comments are always visible. A verification surface uses it to pin the contract to what
    the ship measured rather than re-measuring the panel on its own machine. It is the
    *weaker* of the two pins and speaks only when the run left no ledger record for this
    head; :func:`keel.juryavail.pin` owns that order and is the one place it is written.

    Distinct from :func:`jury_panel_size`, which answers *how many* ballots and is ``None``
    for a verdict predating the ``panelists:`` field. Presence is the weaker question, and
    the one that must not depend on an optional field.

    **Call this only with a head you actually resolved.** Like every reader here it goes
    through :func:`_matches_head`, which reads a blank ``head_sha`` as "do not filter" —
    right for counting evidence, wrong for a pin, which is why the caller refuses a blank
    head first (:func:`keel.juryavail.is_pinnable_head`).

    :func:`jury_participating_vendors` asks that same predicate *itself* rather than
    leaving it to a caller (#1069), and the difference is about who the callers are: this
    one is read from exactly one place, :func:`keel.juryavail.pin`, which owns the pin
    order and so is the right place for the rule; the vendor count is read straight off
    ``keel evidence-verify``'s argv-derived head, where there is no single owner to put it
    in front of.
    """
    return any(
        _is_jury_verdict(item, head_sha=head_sha, covered_heads=covered_heads, enforced=enforced)
        for item in [*(pr_comments or []), *(pr_reviews or [])]
    )


def shipped_panel_decision(
    pr_comments: list[dict[str, Any]] | None = None,
    *,
    head_sha: str | None = None,
    enforced: bool = True,
) -> str | None:
    """The panel decision **this run** recorded, read back off its closure comment (#1068).

    The middle pin, and the one that makes the strongest pin work anywhere. The run's own
    ``ship_run`` ledger record outranks a posted jury verdict — a comment records what
    somebody put on the pull request, the ledger records what the run *did* — but the
    ledger lives under the gitignored ``.keel/state/``, so on a hosted ``evidence-verify``
    or ``merge`` there is no record to read and that precedence held on the shipping
    workstation and nowhere else. A leftover or collaborator-posted ``keel.jury-verdict.v1``
    then answered for a run that had fallen back, and took ``review-verdict-1..3`` off the
    required set.

    The run's decision is already on the pull request: s11 posts the closure comment keel
    renders from that same ledger record, and since #1068 round 6 it carries
    :data:`keel.closure.JURY_PANEL_MARKER` beside the human ``Jury panel:`` line. So this
    reads the run's own statement from the one place that travels with the pull request.

    Three conditions, and each is the same rule its siblings hold to:

    * **Trusted author only** (:func:`_is_trusted_source`). keel posts the closure comment
      on the operator's behalf, which is exactly the authority a posted jury verdict has —
      no more. An untrusted author must not be able to relax the contract *in either
      direction*: neither to claim a fallback that drops the panel item, nor to claim the
      panel sat.
    * **An actual closure comment** (:func:`_has_closure_marker`), so the marker counts only
      inside the artifact that renders it — a reviewer quoting the marker while describing
      this change is prose, the #1026 rule every marker here is read under.
    * **Pinned to this head.** The marker names the head its record was written for and it
      must be the head under verification, because a pull request outlives its heads and a
      pin removes requirements.

    **The latest such comment is the answer, not the first** (#1068 round 7). One head can
    be shipped more than once — a re-run, a force-push back onto the same commit, a second
    ship on a different machine — and each ship posts its own closure comment. ``pr_comments``
    arrives in GitHub's order, oldest first, so this walks the whole list and keeps the last
    match: the newest statement wins, which is the same direction
    :func:`keel.ledger.latest_ship_run_for_pr` selects the ledger record in, and
    :func:`keel.juryavail.pin` ranks the two sources on the premise that they agree about it.
    Returning the first match meant an older ``decision=fallback`` outranked the panel-sat
    ship that followed it — and round 6 emitted no marker at all for a panel that sat, so the
    later run had nothing to outrank the older one *with*. :func:`keel.closure._jury_panel`
    now renders ``decision=available`` too, which is what makes last-wins well defined here.

    ``None`` for everything else — no comment, an older head, a marker keel did not write —
    and ``None`` means *this source is silent*, never a waiver: :func:`keel.juryavail.pin`
    then goes on to the posted verdict exactly as it did before.
    """
    if not head_sha:
        return None
    latest: str | None = None
    for item in pr_comments or []:
        if not _is_trusted_source(item, enforced=enforced):
            continue
        body = _body(item)
        if not _has_closure_marker(body):
            continue
        decision = _jury_panel_decision(body, head_sha)
        if decision is not None:
            latest = decision
    return latest


def _jury_panel_decision(body: str, head_sha: str) -> str | None:
    """The decision ``body``'s panel marker records for ``head_sha``, or ``None``.

    A token parser over one HTML-comment line, not a regex over Markdown: the line is
    :func:`keel.closure._jury_panel_marker`'s exact render, so it unwraps with the same
    :func:`_unwrap_html_comment` a header marker does and splits into
    ``<marker> head=<sha> decision=<value>``. A line that is not that shape is prose and is
    skipped, which is why the human sentence above it — which *names* neither field — can
    never be mistaken for the record.
    """
    for raw_line in (body or "").splitlines():
        tokens = _unwrap_html_comment(raw_line.strip()).split()
        if not tokens or tokens[0] != closure.JURY_PANEL_MARKER:
            continue
        fields: dict[str, str] = {}
        for token in tokens[1:]:
            key, _, value = token.partition("=")
            # First wins, the convention `_fields` already reads headers under, and a
            # token carrying no `=` becomes a valueless key that matches neither field.
            fields.setdefault(key, value)
        if fields.get("head") == head_sha:
            return fields.get("decision")
    return None


def _parse_vendor_count(raw: str | None) -> int | None:
    """Parse a declared vendor count, rejecting anything not a plain non-negative int."""
    if raw is None:
        return None
    try:
        parsed = int(raw)
    except ValueError:
        return None
    return parsed if parsed >= 0 else None


def _is_jury_verdict(
    item: dict[str, Any],
    *,
    head_sha: str | None = None,
    covered_heads: Collection[str] = (),
    enforced: bool = True,
) -> bool:
    """Whether ``item`` is a trusted jury verdict pinned to ``head_sha`` — presence only.

    **Deliberately blind to the consensus** (#1429). Its readers here are the panel-shape
    checks — :func:`jury_participating_vendors`, :func:`jury_panel_size` and
    :func:`panel_verdict_posted` — which size the panel and pin whether it sat. A panel
    that sat and rejected the change still sat, with that many vendors and ballots, so a
    rejecting verdict must keep answering them: reading the consensus there would turn a
    rejection into "no panel", and drop the ballots it owes. Whether the panel *approves*
    is a separate question, answered by :func:`_standing_jury_verdict` and
    :func:`jury_verdict_approves` for the ``jury-verdict`` requirement.
    """
    if not _is_trusted_source(item, enforced=enforced):
        return False
    body = _body(item)
    if _is_ship_assessment(body):
        return False
    return marker_in_header(body) == JURY_VERDICT_MARKER and _matches_head(
        item, body, head_sha, covered_heads
    )


def _standing_jury_verdict(
    items: list[dict[str, Any]],
    *,
    head_sha: str | None = None,
    covered_heads: Collection[str] = (),
    enforced: bool = True,
) -> dict[str, Any] | None:
    """The latest trusted jury verdict answering for ``head_sha``, or ``None`` (#1429).

    **The latest jury verdict is the panel's word**, ordered as :func:`_review_tally`
    orders review verdicts: by when it was posted (:func:`_posted_at` — ``created_at``,
    never ``updated_at``), then by position. A panel re-run on the same head that now
    approves supersedes the rejection before it, and one that now rejects supersedes the
    approval. A jury verdict pinned to an older head is not read: the head that moved
    answers it.
    """
    standing: dict[str, Any] | None = None
    for _, item in sorted(enumerate(items), key=lambda pair: (_posted_at(pair[1]), pair[0])):
        if _is_jury_verdict(
            item, head_sha=head_sha, covered_heads=covered_heads, enforced=enforced
        ):
            standing = item
    return standing


def standing_jury_verdict(
    pr_comments: list[dict[str, Any]] | None,
    *,
    head_sha: str | None,
    covered_heads: Collection[str] = (),
    enforced: bool = True,
) -> dict[str, Any] | None:
    """The jury verdict comment that stands for ``head_sha``, or ``None`` (#1437).

    The merge gate's own reading (:func:`_standing_jury_verdict`): trusted author, the
    jury marker in the header, pinned to the head or a head it covers, latest by when it
    was posted. ``keel ship`` reuses the panel this names instead of convening another,
    so the two can never pick different panels. A blank head is refused here, unlike
    the evidence counters: reuse *replaces* a run, and a panel nobody pinned to a head
    must not stand in for one.
    """
    if not head_sha:
        return None
    return _standing_jury_verdict(
        pr_comments or [], head_sha=head_sha, covered_heads=covered_heads, enforced=enforced
    )


def verdict_head(item: dict[str, Any]) -> str:
    """The head a verdict comment answers for: its ``head:`` field, else its commit."""
    return _verdict_head(item, _body(item))


def _jury_not_approved_finding(
    items: list[dict[str, Any]],
    *,
    head_sha: str | None,
    covered_heads: Collection[str] = (),
    enforced: bool,
    blocking: bool,
    comment_rule: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """The finding for a standing jury verdict whose consensus does not approve (#1429).

    ``comment_rule`` is :func:`comment_consensus`'s record when the opt-in rule was on
    and weighed this verdict without applying; its ``reason`` joins the message, so the
    operator is told which condition held the merge rather than only the consensus.

    ``major`` when ``blocking`` — the ``jury-verdict`` item is required and not deferred —
    so a rejecting panel **holds** the merge with its consensus and head named
    (``jury-verdict-not-approved: the jury's consensus at <head> is REQUEST_CHANGES, not an
    approval.`` in :func:`refusal_reason`). Merely leaving it uncounted would read as
    *missing* and send the operator looking for a comment that is on the pull request.
    ``minor`` otherwise: an advisory panel's rejection is said, never gated on.
    """
    standing = _standing_jury_verdict(
        items, head_sha=head_sha, covered_heads=covered_heads, enforced=enforced
    )
    if standing is None:
        return None
    body = _body(standing)
    token = jury_verdict_token(body)
    if token in APPROVING_VERDICTS:
        return None
    head = _verdict_head(standing, body)
    message = (
        f"the jury's consensus at {head} is {token}, not an approval."
        if token
        else f"the jury verdict at {head} has no readable AI Jury verdict line."
    )
    if comment_rule is not None:
        message = f"{message[:-1]} (comment_consensus not met: {comment_rule['reason']})."
    return {
        "id": JURY_NOT_APPROVED_FINDING,
        "severity": "major" if blocking else "minor",
        "kind": "jury",
        "message": message,
    }
