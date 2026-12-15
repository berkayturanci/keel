# keel CLI reference

```
keel <command> [options]
keel --version
```

> This is the quick reference. For the exhaustive per-flag detail — every parameter's
> type, default, precedence/interaction rules, consent implications, and worked examples
> (including the `/keel:ship` adapter argument grammar) — see
> [`parameter-reference.md`](parameter-reference.md).

## `keel version`

Print the keel version.

## `keel setup [--root DIR] [--adapter-target all|claude|skills] [--wizard] [--force]`

Set up keel in a consumer project in one pass. This command wraps the normal first-run
sequence:

1. create `.keel/project.yaml` if it does not exist;
2. install the requested adapter surface (`all` by default);
3. strict-validate the config and extensions;
4. render the resolved backbone plan.

```bash
keel setup --root .
keel setup --root . --wizard
keel setup --root . --adapter-target claude
keel setup --root . --force
```

Without `--force`, an existing `.keel/project.yaml` is reused so project-owned policy and
extensions are not overwritten. With `--force`, the scaffolded config and generated adapter
files are replaced from the installed keel package, but `.keel/extensions/*` is still never
deleted or rewritten by `setup`.

## `keel validate <project.yaml…> [--root DIR]`

Validate one or more project configs against the bundled schema. Reports `OK` /
`INVALID` / `MISSING` per file; exits non-zero if any file is invalid.

With `--root DIR`, also **strict-validates the extensions** the config references
(resolved under `DIR/<extensions_dir>`): a missing or malformed extension fails the file.
Without `--root`, only the config schema is checked.

```bash
keel validate projects/*.yaml                 # schema only
keel validate .keel/project.yaml --root .   # schema + extensions (use in CI)
```

## `keel plan <project.yaml> [--root DIR] [--command COMMAND] [--tier 1|2|3] [--role LABEL] [--delegate PROVIDER] [--review-delegate PROVIDER]... [--effort low|medium|high] [--team PROFILE] [--live] [--consent-mode MODE] [--approve-scope SCOPE] [--operator ID] [--target TARGET] [--issue-title TITLE] [--issue-body BODY] [--issue-label LABEL] [--declared-file PATH]... [--run-id ID] [--issue N] [--pull-request N] [--json]`

Render the backbone plan for a project: the fixed steps with the project's built-in gates
and extensions slotted in. This is the dry-run view — what an actual run would execute.

`--root DIR` (default `.`) is where extension files are resolved. Extensions that can't be
loaded are reported as warnings on stderr (fail-soft) and the plan still renders with the
built-in gates.

**Activity auto-stamp (1.6.4+).** Pass `--run-id ID` (with optional `--issue`/`--pull-request`)
and `plan` also writes the run's `keel.flows` first phase to `.keel/activity/<run-id>.json`,
so the run shows up on the [keel-visual](keel-visual.md) board **the moment it plans** —
without depending on the agent's per-phase `keel activity` calls. Every command runs `keel
plan` at Step 0, so this makes runs reliably visible. `run-gates` and `merge` advance the
same record (s8, s10). Fail-soft and opt-in: a plain `keel plan` with no `--run-id` stays a
pure read.

```bash
keel plan .keel/project.yaml
keel plan .keel/project.yaml --json
keel plan .keel/project.yaml --command morning --json
keel plan .keel/project.yaml --command ship --live --json
keel plan .keel/project.yaml --command ship --live --approve-scope filesystem,git,github --operator "$USER" --target "issue #123" --json
keel plan .keel/project.yaml --command ship --live --consent-mode standing --json
KEEL_CONSENT_MODE=agent keel plan .keel/project.yaml --command ship --live --json
keel plan .keel/project.yaml --command ship --review-comments summary --reviewers 2 --jury-advisory --json
keel plan .keel/project.yaml --command ship --issue-title "Add setup docs" --issue-body "$ISSUE_BODY" --issue-label enhancement --json
```

With `--json`, the output includes a structured command contract under `contract`: resolved
project config, command step graph, backbone plan, gates, extension hooks, capability
requirements/evaluation, selected GitHub transport, declared side effects, and operator
consent requirements. It also includes the `run_ledger` and `checkpoint` storage contracts
so adapters know where structured run history and resumable run state live. For `ship`
(including the `--compound` profile), it also includes `contract.evidence`: the exact posted GitHub evidence that must
exist before merge. See
[`command-contracts.md`](command-contracts.md).

By default, `plan` renders a dry-run contract. `--live` renders the live preflight contract
for an adapter or orchestrator. If the command has live mutation scopes and the current run
does not approve them with `--approve-scope`, `plan --live` exits non-zero after printing the
resolved contract. Dry-runs never require live-write consent, but still show the live scopes
that would require approval.

Consent mode is resolved as `--consent-mode` > `KEEL_CONSENT_MODE` >
`consent_mode` in `.keel/project.yaml` > built-in `explicit`. `standing` mode accepts
trusted `KEEL_APPROVE_SCOPE` or `automation.approved_scopes`; `agent` mode delegates the
approval prompt to the host agent permission system while keeping the structured contract.

For learning retrieval, repeat `--declared-file PATH` with the expected repo-relative
files before implementation starts. The plan uses these paths together with the issue
title and labels to populate `contract.learnings` and the reviewer brief. This does
not require an existing diff or replace the scope recorded by `keel ship`.

When `--issue-title`, `--issue-body`, or `--issue-label` is supplied for a work-owning
command, the JSON contract includes `issue_intake`. The intake block classifies the issue
as `ready`, `needs-input`, `blocked`, or `out-of-scope`, extracts acceptance criteria and
docs/test expectations, and emits concrete clarification questions. Live work must stop
before mutation when an explicitly supplied issue is not `ready`.

## `keel claim RESOURCE --owner ID [--root DIR] [--json]`

Acquire a single-host resource claim backed by the same atomic `mkdir` primitive used by
core merge execution. A denied claim exits non-zero and reports the current holder when it
is known.

```bash
keel claim merge --owner "ship-pr-123" --root . --json
keel release merge --owner "ship-pr-123" --root .
```

## `keel release RESOURCE [--owner ID] [--root DIR] [--json]`

Release the claim `keel claim` took. `--owner` scopes the release to one holder; omitting
it is the deliberate any-owner escape for clearing a claim whose holder is gone.

```bash
keel release merge --owner "ship-pr-123" --root .
keel release merge --root . --json      # clear a stuck claim, whoever holds it
```

Exit 0 covers two statuses, because both are the state the caller asked for: `released`,
and `missing` — releasing a resource nobody holds is not a failure. A named `--owner` that
does not match the recorded holder exits 1 with status `not-owner` and reports the holder;
an *unidentifiable* holder refuses a named release the same way.

## `keel guard <project.yaml> [--issue NUMBER] [--issue-title TITLE] [--issue-labels L1,L2] [--root DIR] [--json]`

Evaluate an issue against the **deterministic blocker ruleset** and report which
rule(s), if any, fired. Blocker promotion is what unlocks the night-window bypass at
s10 (`keel merge --hotfix`); `keel guard` makes that promotion a verifiable function of
the issue's title and labels instead of pure agent judgment (audit GAP-11).

The matching is pure: given the issue title, its labels, and the configured rules, it
returns the matched rule ids. Rules come from `policy_pack.blocker_rules` when present and
fall back to built-in defaults when absent (back-compatible). The defaults are:

| Rule id               | Kind          | Fires when                                            |
|-----------------------|---------------|-------------------------------------------------------|
| `blocker-label`       | `label`       | issue carries a `blocker` label (case-insensitive)    |
| `hotfix-label`        | `label`       | issue carries a `hotfix` label                        |
| `security-label`      | `label`       | issue carries a `security` label                      |
| `blocker-title-regex` | `title-regex` | title matches `\b(?:hotfix\|security\|blocker)\b`       |

Issue facts are read live from the host with `gh issue view` when `--issue` is given
(fail-soft: a failed fetch falls back to the offline `--issue-title` / `--issue-labels`
flags). Offline, pass the flags directly.

```bash
keel guard .keel/project.yaml --issue-title "hotfix: patch the boot loop" --json
# -> matched: ["blocker-title-regex"], is_blocker: true
keel guard .keel/project.yaml --issue 42        # live fetch of title + labels
```

Override the defaults under `policy_pack.blocker_rules` (each rule needs an `id` and a
`kind` of `label` (with `labels`) or `title-regex` (with `pattern`)); see
[configuration.md](configuration.md).

## `keel merge <project.yaml> --pr N [--root DIR] [--method squash|merge|rebase] [--transport auto|graphql|rest] [--dry-run] [--effort low|medium|high] [--team PROFILE]`

Perform the sanctioned core-owned PR merge path. `keel merge` acquires the merge resource
claim, re-checks the merge window inside that claim, reads the live PR check rollup with
failure-before-pending precedence, runs `evidence-verify` against the current PR artifacts,
requires a SHA-stamped gates-pass for the PR's current head, and only then calls
`gh pr merge`.

**One head throughout.** The merge snapshot (merge state, CI rollup) and the evidence load
(verdicts, changed files, the heads a capture landing covers) each read the pull request's
head. When the two reads name different commits, or either cannot be read, the merge
refuses with *the pull request's head changed while it was being checked* — run it again.
The merge is then pinned to that head on both transports, so GitHub refuses it if the branch
moves after the checks (#1219).

**An evidence refusal names every cause.** When `evidence-verify` is not a pass, the reason
lists each missing item (`missing evidence: review-verdict-1, …`) and each blocking finding
with its message (`blocking finding(s): attribution-label: PR is missing a mandatory
agent:<vendor> attribution label.`). It used to list the missing items alone, so a pull
request held on a finding with every verdict posted was refused with `missing evidence: ` and
nothing after it (#1420).

**A review that requests changes holds the merge (#1426).** `evidence-verify` reads each
verdict's `Verdict:` line: only `APPROVE`, `LGTM` or `PASS` (its first word, any case) counts
toward the tier's reviews, and a reviewer whose latest verdict at the head says anything else
— `REQUEST_CHANGES`, `COMMENT`, no `Verdict:` line at all — refuses the merge by name:
`blocking finding(s): review-verdict-not-approved: alice requests changes at <head>.` Before
#1426 the line was never read, and two `REQUEST_CHANGES` verdicts satisfied a tier of two.

**So does a jury that rejects it (#1429).** Where a gating jury verdict is required, it counts
only when the latest one at the head says `AI Jury verdict: APPROVE`, `LGTM` or `PASS`; a
consensus of `REQUEST_CHANGES`, `ABSTAIN`, `COMMENT` or anything else refuses the merge with
`blocking finding(s): jury-verdict-not-approved: the jury's consensus at <head> is
REQUEST_CHANGES, not an approval.`

**Unless `team.jury.comment_consensus` is on and a `COMMENT` qualifies (#1570).** A `COMMENT`
consensus with no `critical`/`major` item in its findings summary, beside at least
`min_approvals` (default 2) approving review verdicts at the head and none that fails to
approve, satisfies `jury-verdict`. Before merging, `keel merge` then files the summary's
minor findings as one follow-up issue and records it in the run ledger as a `jury_followup`
record. A retry reuses the issue, a filing failure refuses the merge, and `--dry-run` only
reports it. The payload's `comment_consensus_followup` block (`head_sha`, `findings`,
`issue`, `filed`, `reused`) says what happened. See
[configuration.md](configuration.md#jurycomment_consensus--a-comment-panel-with-nothing-blocking).

The gates-SHA check reads the run ledger and requires a `ship_run` record whose
`pull_request.number` matches the PR, whose `git.head_sha` equals the PR's current head
(from the live merge snapshot) — or a head that head **covers**: one it descends from by
`keel capture-land` commits alone (see [`--onto`](#--onto-the-lesson-rides-the-pull-request)),
the same set `evidence-verify` accepts review verdicts for — and whose gates passed (verdict not blocked and every
recorded gate `ok` or `skipped`, none errored). A stale green run from an older head no
longer authorizes a merge of a newer head; if no record matches, the merge refuses with
`no gates-pass recorded for the current head <sha>`. The decision is reported in the
`gates_sha` block of the JSON payload (`matched`, `head_sha`, `run_id`).

**A pull request that is not mergeable says why (#1506).** Any merge state other than `CLEAN`,
`HAS_HOOKS` or `UNKNOWN` still refuses, with a reason that says what to do instead of GitHub's
raw word: `BEHIND` -> `branch is behind <base>; update it: gh pr update-branch N`; `DIRTY` ->
merge conflicts with `<base>`; `DRAFT` -> the PR is a draft, with the `gh pr ready N` hint;
`UNSTABLE` -> read from the CI snapshot: `N check(s) failing: <names>` when any check failed,
else `N check(s) still pending: <names>` (names capped at five), and the bare `PR merge state is
UNSTABLE` only when the snapshot names neither; `BLOCKED` -> always the branch-protection
sentence (required reviews, checks or unresolved conversations), with `; N check(s)
failing|still pending: <names>` appended only when the snapshot has them. The payload keeps
`reason` and adds a machine-readable `reason_code` (`behind`, `conflicts`, `draft`,
`checks-pending`, `checks-failing`, `unstable`, `blocked`, `merge-state`); its `ci` object always
carries `pending_checks` and `failing_checks` name lists (empty when none) and
`check_completed_at`, the completion time of each failing check when the rollup sent one
(empty when none). `keel finish` uses that time to tell a stale evidence run from one that
completed after the verdicts.

Once the merge lands, `keel merge` runs the [`verify-merge`](#keel-verify-merge-projectyaml---root-dir---pr-n---merge-sha-sha---transport-autographqlrest---json)
drift check on it and reports the result as `merge_verification` in the payload and a
`drift :` line in human output. Exit codes: **0** merged and clean, **1** the merge did not
happen, **3** it happened *and* may have written over work another PR merged after this one
branched — a distinct code because "fail" on a landed merge reads as "retry it". On drift
the overtaking pull request is named in full, since the merge is already irreversible and
the operator has to act on it now. Before #934 this check was documented as running after
s10 and was called from nowhere; a stale-base squash reverted #811 on main and nothing
noticed for six days.

### Transport: GraphQL, or REST when the endpoint is blocked

`gh pr view --json` and `gh pr merge` both go over GitHub's **GraphQL** endpoint. On a host
whose egress proxy allows the REST API and blocks GraphQL, every one of them fails before
the claim, the window re-check, the rollup read and the evidence verification have run at
all — so the operator is pushed off the only sanctioned merge path and squashes by hand,
which is how #1169, #1170 and #1171 were merged.

The same questions are available over REST, and `keel merge` asks them there when it has
to. Nothing about the contract changes: the claim, the window, the rollup semantics, the
evidence gate, the SHA-pinned gates-pass and `MERGED` as the authoritative outcome are the
same objects on either wire. The transport is recorded as `transport: gh-graphql` or
`gh-rest` in the merge payload, beside `lock`, `window`, `ci` and `evidence`, and named in
human output only when it is the unusual one. (`keel merge` writes no ledger record of its
own — `keel ship --append-ledger` is what appends to the run ledger.)

```bash
keel merge .keel/project.yaml --root . --pr 456 --transport rest
```

| `--transport` | behaviour |
| --- | --- |
| `auto` (default) | GraphQL first. If a read fails, `gh api graphql` is asked whether the endpoint is reachable at all; only a blocked endpoint switches the run to REST |
| `graphql` | GraphQL only — a failed read is a failure, never re-asked elsewhere |
| `rest` | REST only; the probe never runs |

**The probe runs after a failed read, not before every run.** A host that can reach GraphQL
must cost exactly what it cost before this existed, and asking first would add an API call
to every merge everywhere to answer a question nearly all of them answer the same way. The
probe is still what decides, because a failed `gh pr view --json` says nothing on its own —
no such pull request, no auth, a rate limit and a blocked endpoint all exit non-zero, and
telling them apart by matching on `gh`'s wording is the kind of guess that silently
re-routes a merge.

**The merge is never the call that discovers it.** The transport is settled by the reads,
before anything is written. A merge that failed for an unknown reason may or may not have
landed, and re-driving it over a second wire is how one pull request gets merged twice.

The REST rollup is assembled from two endpoints — `commits/<sha>/check-runs` and
`commits/<sha>/statuses` — and **both have to be readable**. An empty rollup means no check
has reported, which the docs-only carve-out is allowed to merge through; a half that could
not be read means nothing of the kind, so either failing refuses the merge. Both halves are
carried through in the shape GraphQL returns, because `statusCheckRollup` is a **union** and
the reducer reads all of it: a `CheckRun` answers from `status`/`conclusion`, a
`StatusContext` — a commit status, which is how non-Actions CI reports — from `state`. A
failing commit status therefore fails the merge on either wire.

REST's `merge_commit_sha` is **not** GraphQL's `mergeCommit.oid`. GitHub fills it with the
*speculative test-merge* SHA (`refs/pull/<n>/merge`) while the pull request is open, and
replaces it with the commit that landed once it merges — so "merged, and the field is
filled" is true on the first post-merge read even while the cached test SHA is still being
served, and the drift check would judge the test merge instead of the squash. The REST
window read therefore waits until that SHA is **reachable from the base branch**, not
merely present, and `keel merge` prefers the SHA the merge response itself returns.

Both transports pin the merge to the head every check was run against: REST sends
`sha=<head>`, and the GraphQL path runs `gh pr merge --match-head-commit <head>`. `gh pr merge`
applies no pin by default, so keel always passes one; before #1219 only the REST merge did.

Raw adapter `gh pr merge` calls are a spec violation for ship-style flows: adapters should
delegate s10 to this command so lock, window, CI, evidence, and gates-SHA checks are
deterministic.

```bash
keel merge .keel/project.yaml --root . --pr 123 \
  --approve-scope filesystem,git,github --operator "$USER"
keel merge .keel/project.yaml --root . --pr 123 --dry-run \
  --approve-scope filesystem,git,github --operator "$USER" --json
```

`--hotfix` is the audited bypass: it skips both the merge window and the gates-SHA
requirement, still requires explicit consent, and records the bypass (`gates_sha.bypassed`
with `reason: hotfix`).

A `--hotfix` bypass now **requires a recorded justification** (audit GAP-11) — without
one it is refused before any merge work. Provide exactly one of:

- `--blocker-rule <id>` — a [`keel guard`](#keel-guard-projectyaml---issue-number---issue-title-title---issue-labels-l1l2---root-dir---json)
  rule id that **actually fires** for this issue. The merge re-evaluates the ruleset
  against the issue's title/labels, which must come from `--issue <N>` and a successful live
  `gh` fetch — `--issue-title` / `--issue-labels` are refused on this path, so an agent cannot
  justify a window bypass with a title it typed — and refuses if the named rule is unknown or
  did not match.
  Recorded as `hotfix_justification: {kind: "matched-rule", rule_id, matched}`.
- `--operator-override` paired with a named `--operator` — the audited human override for
  a genuine emergency that no rule covers. Recorded as
  `hotfix_justification: {kind: "operator-override", operator}`.

The justification is written into the merge payload (and surfaced in the ledger), so every
night-window bypass carries machine-checkable evidence of why it was allowed.

### Checkpoint gate (audit GAP-13)

After the gates-SHA check and before the merge, `keel merge` requires a **covering
checkpoint** for the run at the merge step (`s10`). This closes the hazard where a run that
never wrote a checkpoint is undetectable: a crash mid-`s10` would otherwise leave the next
session a clean slate that can re-merge or duplicate comments. The decision is pure
([`keel.checkpoint.covering_checkpoint`](../../src/keel/checkpoint.py)); the CLI only reads
the checkpoint file. The result is reported in the `checkpoint_gate` block of the payload:

- **`covered`** — a current checkpoint for this run reached `s10` (its `current_step` is at
  or past `s10`, or `s10` is in `completed_steps`). The merge proceeds.
- **`missing`** — no checkpoint, or the checkpoint is for a different run. Refused with
  `no current checkpoint for run <id> at step s10; write it: \`keel checkpoint … --write --run-id <id> --step s10 …\``.
- **`stale-step`** — a checkpoint for this run that has not reached `s10`. Refused with the
  same `keel checkpoint … --write --run-id <id> --step s10` command to advance it.

The run-id is the gates-SHA `run_id` by default; override it with `--run-id`.

**Back-compat / degrade gracefully.** The gate is enforced **only when checkpointing is
configured** for the project (`policy_pack.reports.checkpoint`). When that key is absent the
gate is **advisory** (`status: advisory-skip`) and the merge proceeds — flows that never
write checkpoints keep working unchanged.

`--no-checkpoint-gate` is the audited escape (mirroring `--operator-override`): it bypasses
the gate for callers that legitimately do not checkpoint. It **requires a named
`--operator`** and records the bypass in the merge payload
(`checkpoint_gate: {status: "bypassed", operator}`).

**After the merge lands, the checkpoint records it (#1448).** Once GitHub has merged the
head, `keel merge` reads the run's checkpoint and, when it belongs to the same run-id,
writes it back through the pure `keel.checkpoint.mark_merged`:

- `state.merge` becomes `merged`
- `s10` is added to `completed_steps`
- `current_step` moves to `s11` (a run already past `s10` keeps its step)
- `state.stop_reason` is cleared

`keel status` then reports the run as waiting on `capture`, not on the merge window, until
capture and close run. Before #1448, every merged run stayed at `s10 / not-started` for as
long as its checkpoint existed.

This write happens whether the gate above was enforced, advisory or bypassed: it touches only
a checkpoint that names this run. It is **fail-soft**: a missing, foreign, unreadable or
unwritable checkpoint never turns a landed merge into a failure. The outcome is reported in
the payload:

- `checkpoint_update: {updated: true, run_id, current_step}` — the checkpoint was rewritten.
- `checkpoint_update: {updated: false, reason}` — nothing was written. The reason is
  `no run-id`, `no checkpoint for run <id>`, or `checkpoint not updated: <error>`.

A dry run, a refused merge or a failed `gh` merge never reaches this step, so it carries no
`checkpoint_update`.

## `keel finish <project.yaml> --pr N --issue I [--root DIR] [--reviews FILE] [--closure FILE] [--ci-timeout S] [--ci-interval S] [--ci-settle S] [--rerun-flaky NAME]... [--method squash|merge|rebase] [--transport auto|graphql|rest] [--run-id ID] [--head-sha SHA] [--branch NAME] [--capture-status S] [--capture-reason TEXT] [--capture-artifact REF] [--implementer NAME] [--approve-scope SCOPE] [--operator ID] [--consent-mode MODE] [--dry-run] [--json]`

Finish an open pull request the way operators used to hand-chain it (#1505). It is a
separate subcommand rather than a `keel ship --finish` flag because `ship` is one assessment
of one head, with its own flag set and a ledger record; finish is a *sequence* over several
commands, and a flag on `ship` would have had to refuse most of `ship`'s other flags.

The steps run in this order and stop at the first one that does not pass:

1. **`review`** (only with `--reviews FILE`): `keel review --live --reviews FILE`, the same
   handler, so its attribution-label and head-pin refusals apply. Reviews are posted first so
   they are on the pull request while CI is still running. `--closure FILE` is passed along and
   is refused without `--reviews`, since the review step is what posts it.
2. **`ci`**: poll the pull request's merge snapshot (the same rollup `keel merge` reads) until
   it passes, a check fails, or `--ci-timeout` seconds (default 1800) have elapsed, every
   `--ci-interval` seconds (default 30). Pending and failing checks are named with the same
   wording `keel merge` uses (`2 checks still pending: build, lint`). **A timeout is reported
   as a timeout and exits 1**; the loop is also capped at a fixed number of polls so a clock
   that stops advancing cannot keep it alive. An unreadable snapshot once the budget is spent is
   also a `timeout`. Three unreadable snapshots in a row fail the step
   (one dropped request does not). An empty check set is waited on for `--ci-settle` seconds (default 120, never past the
   timeout), because right after a push the rollup is empty until the workflows register;
   checks that appear in that time are waited for as usual. Only a set still empty after the
   grace proceeds, since whether that is acceptable (docs-only) is the merge gate's decision.
   `--ci-settle 0` accepts an empty set at once.
   `--rerun-flaky NAME` (repeatable) allows one rerun of a failed check called *exactly*
   `NAME` (`gh run rerun --failed` on its Actions run, once per run even when several named
   checks are jobs of the same run; a cancelled or timed-out job counts as failed). It applies only when every failing
   check is so named and has not been rerun; any other failure ends the wait. The rerun is
   deferred while any check is still pending (`gh run rerun --failed` is refused on a run with
   jobs in flight), within the budget. A failure still showing after the rerun is waited out for
   `--ci-settle` seconds, not read as the rerun failing.
   **Stale evidence checks** (#1591). `keel evidence (verify)` and `keel evidence (required)`
   are re-requested once, the same way, when their latest failure completed *before* the
   newest trusted review-verdict or jury-verdict comment (`created_at`; the marker has to be the
   comment's header, `author_association` has to be `OWNER`, `MEMBER`, or `COLLABORATOR` —
   the same rule as the evidence gate, and a missing association does not count — and an edit
   does not move `created_at`). An untrusted comment cannot move that clock. That is the
   push-time run, which finished before the verdicts existed. Finish reads the comment list
   once. Both checks share the verify job's Actions run, so one `gh run rerun --failed`
   covers the published check-run even when that check has no Actions link of its own,
   including when `--rerun-flaky` names other checks in the same request. A request that
   names only the verify job is not queried twice. The re-request happens at most once per
   finish run, not once per check name. While the re-requested verify job is still queued or
   in progress, the published required check keeps waiting even after `--ci-settle`; that
   wait is still bounded by `--ci-timeout` and the poll cap, and it is never a pass. A
   failure that is still red after the one re-request stops the step, and the reason names
   the evidence run (`https://github.com/<owner>/<repo>/actions/runs/<id>` when the config
   has `owner` and `repo`) only when an evidence check is actually still failing. A red
   published check that has no Actions link, and whose verify job is not in the request,
   stops the step rather than passing. A failure that completed at or after the verdict, a
   check with no completion time, a naive verdict time, and a comment list that cannot be
   read are not stale: they stop finish, and are not turned into a pass. The evidence workflow
   also listens for `issue_comment`. That event is safe — it runs from the default branch
   and does not check out the pull request — and finish does not wait on it. A red check
   ends this step on the poll that sees it, which is before a comment-triggered run has
   registered, and on some pulls that run never starts.
3. **`window`**: if the project's merge window is closed, finish says so and stops with status
   `window-closed` (exit 1). There is no bypass: finish has no `--hotfix`.
4. **`ship`**: `keel ship --live --append-ledger --pr N --issue I`, with `--run-id`,
   `--head-sha`, `--branch`, `--capture-reason`, `--capture-artifact` and `--implementer`
   passed through, and `--capture-status` defaulting to `not-run` (ship requires one for a
   live append, and finish runs before capture, so the record carries no capture claim; pass
   another value to state one). It records the gates-pass ledger entry the merge looks for, and
   the step fails if ship does not record a matching gates-pass for the head.
5. **`merge`**: `keel merge --pr N --issue I --method M`, which re-checks the window, CI,
   evidence, attribution, the gates-pass for the head, the checkpoint gate and head drift.

Every step runs the existing handler with the existing flags plus the consent flags
(`--approve-scope`, `--operator`, `--consent-mode`) given to finish, so each refusal those
commands have still applies. Finish adds none and offers no way around one:
`--no-checkpoint-gate`, `--operator-override` and `--hotfix` are not accepted. After a merge,
closing the issue and capture remain `keel close-reconcile` and `keel capture-land`.

`--dry-run` prints the plan (the steps that would run, in order) and does nothing else.
`--json` prints one `keel.finish.v1` document: `status` (`pass`, `fail`, `timeout`,
`window-closed` or `dry-run`), `stopped_at`, `reason`, and a `steps` array with each step's
`status`; the sub-commands' own output is embedded under `output` (a failed step's `reason`
carries the sub-command's blocking cause — its structured `error` / `reason` / missing
consent scopes / merge block / run-controls halt, falling back to the last line of its
stderr), and the `ci` step always carries
`polls`, `elapsed`, the last `ci` snapshot (`null` before one was read) and the checks it
`reran`. Exit code 0 means the
pull request merged (or `--dry-run`); 1 means it stopped.

## `keel jury-diff <project.yaml> --diff FILE --out FILE [--pr N | --pr-body-file FILE] [--root DIR]`

Write the diff the jury reads. With `knobs.team.jury.base_facts` on, the PR's `## Base facts`
section goes ahead of the diff, framed as claims for the panel to verify against the head
checkout (#1570; see
[configuration.md](configuration.md#jurybase_facts--the-claims-a-change-makes-about-code-outside-its-diff)).
This is how the s7 panel the adapter dispatches gets the same input as the s8 `jury` gate,
which reads the section itself.

```bash
keel jury-diff .keel/project.yaml --root . --pr 42 --diff "$DIFF" --out "$DIFF.jury"
(cd "$JURY_WT" && jury --format json --diff-file "$DIFF.jury" -o report.json)
```

`--pr` reads the body from GitHub, and `--pr-body-file` reads it from a file (offline). With
the option off, or no facts stated (no section, an empty one, the template prompt, or
`none`), `--out` is `--diff` unchanged. An unreadable pull request gives a warning and the
diff alone, never a refusal. An unreadable `--diff`, `--pr-body-file` or config, or an
unwritable `--out`, exits 1.

## `keel attribution --vendor VENDOR [--model MODEL] [--profile NAME] [--config FILE] [--json]`

Print keel's own attribution labels for a delegate vendor/model pair. This is the **only**
sanctioned way for an adapter to learn what to label a PR with: `keel.agents.attribution()`
defines the vocabulary, and re-deriving it in prose is what produced `agent:gemini` /
`model:gemini` for a run keel calls `agent:agy` / `model:gemini-3` (issue #1013).

```bash
keel attribution --vendor agy --model gemini-3.8-flash-high
# agent_label   : agent:agy
# model_label   : model:gemini-3
# system        : agy:gemini-3.8-flash-high

keel attribution --vendor agy --model gemini-3.8-flash-high --json
# {"agent_label": "agent:agy", "model_label": "model:gemini-3", "system": "agy:gemini-3.8-flash-high"}
```

`--json` prints the attribution record itself, so it can be consumed directly (it is the
same shape as the `attribution` block a delegate result carries). Apply `agent_label` and
`model_label` to the PR verbatim, and record `system` as the run's implementer string.

`--model` is optional: without it there is no `model_label` (human output prints
`not recorded`, JSON prints `null`) — attribute no model rather than one that was merely
asked for.

`--profile NAME` names the `knobs.delegate_profiles` entry that ran and requires
`--config`. The result then carries `delegate_profile`, so the s11 closure can say *which*
CLI ran rather than just `cli`, and the model falls back to the profile's own `model` when
`--model` is omitted. A `--vendor` that contradicts the profile's `vendor` is refused
rather than silently overridden.

`--config` also switches on vendor validation: a vendor that is neither a built-in delegate
vendor nor a configured delegate profile is refused. Without `--config` any vendor is
accepted, because the run ledger carries values written by older runs and a lookup with no
project config cannot tell a legacy value from a typo.

## `keel post-comment <project.yaml> --target issue:N|pr:N --artifact ARTIFACT --body-file FILE [--run-id ID] [--dry-run] [--json]`

Post or update a deterministic GitHub issue/PR artifact comment. `post-comment` reads the
rendered Markdown from `--body-file`, validates that it contains the marker required by
`--artifact`, resolves the selected GitHub transport, and then posts through the GitHub
issue-comments API. PR conversation comments use the same endpoint as issue comments, so
`--target pr:N` still lands in the PR timeline.

```bash
keel post-comment .keel/project.yaml --root . \
  --target pr:456 --artifact review-verdict \
  --body-file /tmp/review-verdict.md --run-id "$RUN_ID"
keel post-comment .keel/project.yaml --root . \
  --target issue:123 --artifact closure-comment \
  --body-file /tmp/closure-comment.md --run-id "$RUN_ID" --json
```

Supported artifacts are `ship-provenance`, `closure-comment`, `issue-update`,
`review-verdict`, `jury-verdict`, `review-cycle-summary`, `extension-result`,
`step-handoff`, and `run-control-halt`. When
`--run-id` is supplied, the command edits the latest existing comment that has the same
marker and run id; otherwise it posts a new comment. Bodies that are missing the expected
marker, or that look like a literal `@/tmp/...` placeholder, are rejected before any
public write.

When a run intentionally posts multiple comments for the same artifact type, use a stable
sub-key in the run id, for example `"$RUN_ID:reviewer-a"` and `"$RUN_ID:reviewer-b"` for
two review verdicts. Reusing the exact same marker and run id is an update request.

Raw adapter `gh issue comment`, `gh pr comment`, and hand-rolled comment API calls are a
spec violation for ship evidence artifacts: adapters should delegate closure comments,
issue updates, review verdicts, and jury verdicts to this command so marker validation,
transport selection, and same-run idempotency are enforced in core.

## `keel review-cycle-summary --findings FILE [--head-sha SHA] [--run-id ID] [--json]`

Render the deterministic multi-reviewer review-cycle summary comment from a structured
findings bundle, so `/keel:review-cycle` and `/keel:pr-loop` post a byte-stable consolidated
comment instead of improvising the layout. `--findings` is a JSON array of reviewer objects
(`{ "codename", "focus", "verdict", "findings": [{"severity","location","description",
"suggested_fix"}], "clean_areas": [...] }`). The renderer emits one section per reviewer plus a
Consolidated Summary whose severity histogram — not the verdict strings — drives the merge
recommendation (`critical` folds into `blocker`). It prints the rendered body to stdout (or a
`{marker, reviewers, body}` object under `--json`); post it with `keel post-comment --artifact
review-cycle-summary`. When `--run-id` is supplied an invisible `keel.run-id` marker is embedded
so an idempotent re-post edits the existing comment in place.

```bash
keel review-cycle-summary --findings cycle.json --head-sha "$SHA" \
  --run-id "$RUN:cycle-summary" > summary.md
keel post-comment .keel/project.yaml --root . --target pr:456 \
  --artifact review-cycle-summary --body-file summary.md --run-id "$RUN:cycle-summary"
```

## `keel render-report --kind coverage|deps-audit|flake-audit|scan-finding|triage-audit --payload FILE [--json]`

Render a deterministic reporting body from a structured JSON payload, so the audit/report
adapters post byte-stable output instead of composing tables in prose. `--payload` is a JSON
object of the selected renderer's fields; the command prints the rendered Markdown to stdout
(or a `{kind, marker, body}` object under `--json`). The five kinds and their markers:

| `--kind` | renderer | marker | used by |
|---|---|---|---|
| `coverage` | `render_coverage_delta` | `keel.coverage-delta.v1` | `/keel:coverage` |
| `deps-audit` | `render_deps_audit` | `keel.deps-audit.v1` | `/keel:deps-audit` |
| `flake-audit` | `render_flake_audit` | `keel.flake-audit.v1` | `/keel:flake-audit` |
| `scan-finding` | `render_scan_finding_issue` | `keel.scan-finding.v1` | `/keel:regression`, `/keel:review-all-day` |
| `triage-audit` | `render_triage_audit` | `keel.triage-audit.v1` | `/keel:triage` |

The reporting kinds keep their load-bearing codename (`COVERAGE-<PR>-…` etc.) as the rendered
body's first line so the adapter's find-by-prefix idempotency still works; the timestamped
codename is supplied in the payload, so the renderer stays pure.

```bash
keel render-report --kind coverage --payload coverage.json > body.md
keel render-report --kind triage-audit --payload audit.json --json
```

## `keel review <project.yaml> --pr N (--reviews FILE | --from-jury FILE) [--root DIR] [--issue N] [--closure FILE] [--reviewers 1|2|3] [--jury] [--no-jury] [--jury-advisory] [--head-sha SHA] [--changed-file PATH] [--run-id ID] [--verify] [--dry-run] [--live] [--consent-mode MODE] [--approve-scope SCOPE] [--operator ID] [--effort low|medium|high] [--team PROFILE] [--json]`

Orchestrate a supplied review *evidence bundle* in one deterministic command. The host
agent runs the actual reviewers and produces the review content; `keel review` is **not**
an agent spawner — it takes that content and collapses the previously hand-done
`render_review_verdict` + N× `post-comment` + `evidence-verify` sequence into a single
idempotent step.

`--reviews` is a JSON array of review objects, each shaped
`{ "reviewer": str, "verdict": str, "scope": str?, "findings": [{"severity","message"}]?,
"testing": str?, "vendor": str?, "model": str? }`. Each review is rendered via
`keel.artifacts.render_review_verdict`, head-pinned to the PR's current head SHA, and posted
to the PR through the same post-comment path with a stable per-reviewer run-id sub-key
(`<run-id>:rv-<reviewer-slug>`). When a review item carries `vendor` (and optionally
`model`), those are rendered as structured `vendor:` / `model:` provenance lines on the
verdict so a later `evidence-verify --require-distinct-vendors` can enforce that the required
verdicts came from distinct vendors. Provenance is omitted entirely when not supplied, so the
default verdict rendering is unchanged.

`verdict` is posted as written, on the verdict's `Verdict:` line — a `REQUEST_CHANGES` review is
a real review and is posted like any other. What it does to the merge is `evidence-verify`'s
call (#1426): only a verdict whose first word is `APPROVE`, `LGTM` or `PASS` counts toward the
required number, and a reviewer whose latest verdict at the head does not approve holds the
merge with a `review-verdict-not-approved` finding. So `--verify` after posting a rejection
reports a failure, as it should.

The required reviewer count is resolved from the live diff tier using the exact same logic
`keel evidence-verify` uses (`ship.resolve_review_contract`). If fewer reviews are supplied
than the tier requires, the command fails rather than silently under-posting evidence; an
exact count or more is allowed. The one exception is a bundle that carries a verdict that does
not approve (`REQUEST_CHANGES`, `COMMENT`, …): it posts below the count, because that verdict
holds `keel merge` on its own (#1426) and refusing it would only hide the rejection (#1423).
`--reviewers` overrides the required count.

### Attribution labels are checked before anything is posted (#1504)

`keel review --live` reads the pull request's labels (it already fetches them) and, when
the evidence gate is enforced on the PR, runs the presence half of the attribution rule
that `evidence-verify` and `keel merge` apply later. A PR with no `agent:<vendor>` label is
refused with exit 1 and **nothing posted**; the message names the fix, for example
`gh pr edit 42 --add-label 'agent:<vendor>' --add-label 'model:<base>'` (placeholders are
quoted so the line parses; the real labels appear when the PR's ship_run ledger record, read from the configured
ledger path, names the implementer; otherwise the quoted placeholders are printed and `keel attribution --model <model>` writes the real labels). "Governed"
is decided from the PR's labels, its own head ref, its comments and reviews and that
ledger record, as `evidence-verify` does — except that an unreadable or corrupt ledger reads as no record here (fail-open: review is not refused for it, while `evidence-verify` stops on it). A PR without a `model:<base>` label only gets a warning on stderr.
A PR the gate does not govern, one carrying the waiver label, and unreadable labels are not
refused, and `--dry-run` reads no labels, so it never reports this.

### Jury flags — `keel review` resolves the same contract as every other surface

`--jury` / `--no-jury` / `--jury-advisory` are accepted here and mean exactly what they mean
on `keel ship`, `keel plan`, `keel step-verify`, `keel evidence-verify` and `keel merge`;
all six resolve the review contract through `ship.resolve_review_contract`, and the resolved
document is published as `review_contract` in `--json` output (and as the `jury:` line of the
human-readable summary), so the six can be checked against each other rather than assumed
equal. Until #1043 this command defined none of them and hardcoded them false, which made its
`--verify` report **bench-authoritative but jury-blind**: on a plain (non-panel) tier-3
project it could report `jury-verdict` as required while the `keel ship --no-jury` run that
produced the pull request was told never to post one.

The flags **never move the reviewer bench** — that is a pure function of config + tier + role
+ `--reviewers` / `--review-delegate` — so the set of verdicts this command posts is
identical with and without them. They own the jury line only. Precedence is unchanged and is
`ship.resolve_jury`'s: a `knobs.team` jury-panel tier > `--no-jury` > `--jury` > tier-3
auto-jury > off, with `team.jury.mode: advisory` able to make an *enabled* jury advisory.

`--from-jury` is orthogonal to all three: it decides *where the verdicts come from* (the
panel's ballots rather than a host bundle) and always posts the panel's own
`keel.jury-verdict.v1` consensus record, while the flags decide *whether the contract
requires a jury verdict*. `--from-jury` additionally declares the real panel size, which on a
jury-panel tier sizes the required verdict count. On such a tier the panel outranks the
flags entirely: `--no-jury` / `--jury-advisory` are recorded in `assignment.warnings` and not
applied, because the panel is that tier's only review.

Pass a run's ship flags through to its `keel review` call. `keel review --verify` re-runs
`evidence-verify` against the contract *this command* resolved, so `keel ship --no-jury`
followed by a bare `keel review --verify` asks two halves of one run for two different gates.

### `--from-jury FILE` — the ai-jury panel *is* the review

Exactly one of `--reviews` and `--from-jury` is required: the bundle is the host's, or the
panel's. `--from-jury` takes an **ai-jury JSON report** (`jury --format json`, report schema
1.1+, which carries the top-level `reviewers` ballot array) and maps it onto the same bundle:

- one head-pinned `keel.review-verdict.v1` per panelist **that counts as a review**,
  carrying the `vendor:` and `model:` that actually produced that ballot — the chair is
  not a panelist and does not get one. A ballot counts as a review iff it is a panelist,
  its scope is substantive, and its verdict is not `ABSTAIN` (ai-jury's `is_review`,
  honoured via schema ≥1.2 `counts_as_review` / `scope_substantive` when present). An
  abstention does not inflate `panelists` and is not posted as `review-verdict-*`;
- the panel's own `keel.jury-verdict.v1` consensus comment, in the same call, so ballots and
  verdict are pinned to the same head SHA by construction. It declares `panelists: <N>`
  beside `vendors: <N>`, which is how the panel's size reaches a later evidence check;
- a `panel` block in the `--json` result — the ballots, the distinct vendors, and the
  **verified** consensus findings in keel's severity vocabulary (`critical`/`major` ⇒
  `block`). That block is the s9 fix-loop input, so a panel's findings gate exactly as a
  host reviewer's do: write that block to a file and hand it to `keel fixloop brief
  --findings` to open the round — the block is a `{"findings": [...]}` envelope, which is
  a shape `--findings` reads as-is, so its array needs no reshaping.

`scope` and `testing` come from the report when schema ≥1.2 carries them. Older reports
may derive a `Checked …` scope from finding paths only when those paths exist and the
verdict is not `ABSTAIN`. An empty or abstaining ballot never gets an invented
`Checked the changed-file diff…` opener — that phrase is keel's own `verdict_substance`
escape hatch, and using it here made an abstention look like a review.

On a tier whose `knobs.team` review policy is `jury`, the required verdict count *is* the
panel size, so a report with fewer ballots than the panel declared fails closed. A report
that carries no ballots at all is refused with the command that produces one, rather than
posting a thinner review.

```bash
# s7 on a `review: jury` tier: one panel run, then one posting call.
jury --format json --diff-file "$DIFF" -o ".keel/state/jury/$RUN_ID.json"
keel review .keel/project.yaml --root . --pr 456 \
  --from-jury ".keel/state/jury/$RUN_ID.json" --run-id "$RUN_ID" --live
```

```bash
# Dry by default: render and print what it WOULD post; no PR fetch, no post.
keel review .keel/project.yaml --root . --pr 456 \
  --reviews /tmp/reviews.json --json

# Live: post each verdict plus the closure to the PR and linked issue, then re-verify.
keel review .keel/project.yaml --root . --pr 456 --issue 123 \
  --reviews /tmp/reviews.json --closure /tmp/ship-run.json \
  --verify --live --approve-scope github --operator "$USER"
```

`--closure` takes an optional `ship_run`-shaped JSON record, rendered via
`keel.closure.render_closure_comment` and posted to both the PR and `--issue` as the
`closure-comment` artifact (sub-key `<run-id>:closure`). `--verify` runs the
`evidence-verify` check after posting and folds its pass/fail into the result (and exit
code). `--head-sha` / `--changed-file` supply fixtures so a dry run fetches no pull-request data and
stays deterministic. It is not offline, though: every run, dry or live, first requires `gh` on
`PATH` and authenticated (it runs `gh auth status`) and refuses otherwise, and it needs a config
that names both `owner` and `repo`.

Dry by default: renders the bundle and prints `DRY-RUN:` lines for each planned post with
no network writes. `--live` actually posts and is consent-gated exactly like other live
commands (`assert_operator_consent`). `--json` emits the full plan: rendered bodies, post
targets, resolved tier, required vs. supplied count, and the verify outcome.

## `keel worktree-remove WORKTREE [--root DIR] [--json]`

Safely remove a worktree after validating that the path is nested under the repository root
and appears in `git worktree list --porcelain`. The command refuses the repository root,
filesystem roots, paths outside the repository, and fabricated unregistered paths before
delegating to `git worktree remove --force`.

## `keel ledger <project.yaml> [--root DIR] [--limit N] [--json]`

Read the structured run ledger offline. The default path is
`.keel/state/run-ledger.jsonl`; projects can override it with
`policy_pack.reports.run_ledger`.

```bash
keel ledger .keel/project.yaml --root . --json
keel ledger .keel/project.yaml --root . --limit 10
```

Missing ledgers are not errors: JSON output returns `status: "missing"` and
`records: []`. Invalid JSONL or unsupported record schemas are errors because adapters
must not build morning/wrap/capture reports from corrupted history. A record whose
`record_type` names a kind this keel does not know is the one exception: it is skipped,
with one `warning:` line on stderr per kind, so a later keel may add record kinds (see
[forward compatibility](command-contracts.md#run-ledger-block)).

`keel ledger` lists every kind it knows — `ship_run`, a live swarm run's
`consent_delegation` records, and the `jury_followup` records `keel merge` writes — in the order written, with `record_types` counting each kind
(the text output's `by type` line). `capture_health` reads the ship runs alone. Every other
reader is handed ship runs only.

`ship` (in either profile) can append one `ship_run` record with:

```bash
keel ship .keel/project.yaml --root . --live --append-ledger \
  --run-id "$RUN_ID" --issue 123 --pull-request 456 \
  --capture-status applied --implementer "codex:gpt-5" \
  --reviewer-agent "reviewer-a:gpt-5" --tester "tester:gpt-5-mini" \
  --host-agent claude --transport gh --profile standard \
  --approve-scope filesystem,git,github --operator "$USER" --json
```

`--pull-request` records a PR number without asking keel to query CI. `--pr` still means
"look up this PR's CI status" and therefore requires a GitHub transport that supports
check runs. Dry-run output includes the same would-be record but never writes the file.
`--capture-status` is required for live appends so offline capture verification never has
to infer status from closure comments. A run that never reached capture says so with
`--capture-status not-run`: the flag stays required, but the record carries no capture
marker and claims no outcome. Use it to re-record gates for a **rebased** PR — gates are
pinned to the head SHA, so a new head needs its own record. A second record carrying a
marker **for the same head** is refused; a new head may carry its own (#1157). Keyed by
pull request alone, the refusal outlived the head it was written for: a pull request whose
first ship run was red could never write the passing record the merge gate asks for, and
the only exit was editing an append-only ledger by hand.

`--host-agent` and `--transport` (`gh`|`mcp`) record the s0 preflight **run context** on
the `ship_run` record so it becomes durable PR evidence. `--transport` defaults to the
transport keel resolved for the run when the flag is omitted (e.g. `gh` when an
authenticated `gh` CLI is present, otherwise the host GitHub MCP/API). `--profile`
(`standard`|`compound`) is threaded into the record, the jury mode is derived from the
resolved review contract, and the consent summary (status + approved scopes) is derived
from the existing `--operator`/`--approve-scope` inputs. The s11 closure comment renders
all of this as a deterministic **Run context** block (host agent / transport / profile /
jury / consent); missing fields degrade gracefully (`unknown`/`off`/`none`).

On a live append, a missing `--host-agent` emits a run-context warning by default. Add
`--strict-run-context` to fail instead of writing a ledger record when required run-context
fields would degrade. `--transport` is auto-filled from the resolved GitHub transport when
omitted, so adapters should not echo a stale transport value.

## `keel capture-land <project.yaml> [--root <dir>] [--pr <N>] [--issue <N>] [--artifact <path>] [--remote <name>] [--onto <branch>] [--write] [--attempts <N>] [--dry-run] [--json]`

Land this run's learning document on a branch — the pull request's own under `/keel:ship`
(#1203), or `origin/<base_branch>` without `--onto` (#1163).

`policy_pack.capture.learning.sink` writes one Markdown learning per applied capture, and
with a **relative** sink path — `.keel/learning/`, the default keel dogfoods — the file
lands in the working tree untracked. Before this command keel stopped there, so the lesson
was written and thrown away: s2 cuts the next worktree from `origin/<base_branch>`, every
CI runner clones fresh, and s10's pre-clean deletes the worktree outright. The capture
contract's `durable_artifacts.commit_required` said the file *had* to be committed;
`durable_artifacts.land_command` now names what commits it.

**This is not a merge path.** It pushes one commit carrying one file. `keel merge` at s10
remains the only way a pull request reaches the base branch, and the landing touches no
merge claim and no merge window.

```bash
keel capture-land .keel/project.yaml --root . --pr 456 --issue 123 --onto "$BRANCH" --write --json
```

### `--onto`: the lesson rides the pull request

`/keel:ship` lands the lesson **onto the pull request's own branch**, at s10 and before the
evidence gate, so the squash carries it into the base branch with the work it describes. It
cannot be forgotten — there is no second pull request to merge — and it never pushes to the
base branch, so branch protection never sees it.

The commit moves the head that every review verdict and the gates-pass are pinned to, so
`keel evidence-verify` and `keel merge` accept a pin for head **H** on head **H′** exactly
when every commit between them:

- has **one parent** — a merge commit could carry anything;
- carries the **`keel.capture-land.v1:` marker line** — the exemption is for commits that say
  they are a landing, not for any edit that touches the sink;
- differs from its parent by **exactly one path, inside the configured sink**;
- and that path was **added or modified** — never renamed, copied or removed.

The last rule is not decoration. GitHub's API reports a rename as *one* entry naming where the
file went, so a marker-carrying commit that moved `src/keel/cli.py` into the sink would read as
one path inside it; the reader counts the path it came from too, and the status is refused.

**Every reader of a head honours it, the panel pin included.** The review verdicts, the
gates-pass, the jury vendor count and panel size, and the pin that decides the review contract
all answer for a covered head. The pin keeps its strict one-head rule — it removes requirements
— and is simply asked once for the current head and once for each head it covers; asked only
about the landing's head it missed all three of its sources and let the contract be re-derived
by probing the landing machine.

Any other commit invalidates the pins exactly as it always did. The walk runs back from the
current head, reads each commit from the API so it answers the same on a CI runner as in a
worktree, and stops at the first commit that is not a landing — ordinarily two reads. It only
applies to a project whose sink is inside the repository with capture enabled.

Without `--onto` the commit goes to the base branch, which is what #1163 shipped and what a
protected base refuses.

### `--write`: the lesson is written here, and recorded at s11

`/keel:ship` passes `--write`, and the command writes the lesson before it lands it. The
document is rendered from the pull request's files, its issue, and the **gates-pass s8
recorded for the pull request's head** — s10 runs no gates, so their words come from that
record, and with no gates-pass for the head nothing is written (`failed`). **Nothing is
appended to the run ledger.** The capture is recorded at s11, after the merge, by
`keel ship --live --append-ledger --capture-status applied --capture-artifact <plan.path>` —
which records a named artifact rather than rendering a second copy of it.

The first shape wrote the lesson with `keel ship --append-ledger` at s10 instead, and that is a
ship-run recorder: it appended an `applied` capture for a merge that had not happened. The
ledger keeps one capture marker per pull request and head, so when the merge then failed, the
row that would have said so was dropped — the second append exits 0 and writes nothing,
measured — and the capture health summary reported the open pull request as a clean capture.

**One lesson per pull request.** The sink's filename carries the date, so a retried s10 — the
merge window closed, and the run resumes the next morning — would render a second document
and land it beside the first. `--write` first reads the pull request's commits for a lesson a
landing already put there: a commit carrying the marker that `capture.capture_only_descent`
accepts against its own parent, whose path the pull request still changes. Found, it is
reported `already-landed` and nothing is written or pushed — which is also how s11 recovers
the path when s10's output is gone. Only commits carrying the marker are read, at most ten.

The lesson's changed files leave out the sink's own documents
(`capture.lesson_changed_files`): once a lesson has landed, the host lists it among the pull
request's files, and the record appended after the merge must fingerprint the same lesson as
the document written before it. A lesson that did not land is removed rather than left
untracked in the checkout (`local_copy: removed`). `--write` refuses `--artifact` (it lands
what it writes) and `--dry-run` (a dry run writes nothing to land), and needs `--pr`; a sink
outside the checkout reports `not-required` without reading anything — s11 writes that one.

With neither `--write` nor `--artifact`, the path is read from the `capture.artifact` field of
the newest `ship_run` ledger record for `--pr`.

### Why plumbing, and not a checkout

The obvious recipe — switch to the base branch, pull, add, commit, push — cannot run on
the topology keel uses for itself. s2, `overnight` and `swarm` all execute s0–s12 **inside
a worktree** while the primary checkout holds the base branch:

```
$ git switch main            # from inside .claude/worktrees/<wt>
fatal: 'main' is already used by worktree at '/…/keel'
```

So the commit is built with plumbing instead — `hash-object`, `ls-tree`, `mktree`,
`commit-tree` against `<remote>/<base_branch>` — and the base branch is never checked out.
The same command therefore runs unchanged from a worktree, from the primary checkout, and
from a fresh CI clone.

### Concurrency

A push is a plain fast-forward, never forced. If the target branch moved between this
command's read and its push — another push to the pull request's branch, or, without `--onto`,
another ship landing on the base — the push is rejected, the command re-reads the branch as
it now is, rebuilds its commit on top, and pushes again, up to `--attempts` (default 3) times.
Forcing would discard whatever the other push brought.

**Only a ref that moved is retried.** git exits 1 for every rejection, so the two are told
apart by what it says: `fetch first` and `non-fast-forward` mean the branch moved and
rebuilding will work, and anything else — a protected branch, a declining `pre-receive`
hook, a permission error — is a refusal that will refuse again. Retrying those burned three
pushes on something that could not succeed and then reported the branch as having *"moved
under every one of 3 attempt(s)"*, naming a cause that had not happened and hiding the
server's own reason. An unrecognised failure counts as a refusal, not as contention: this
pushes to a shared branch, so it stops and reports rather than guessing.

### Branch protection

Without `--onto`, a base branch that requires pull requests refuses this push, and so does one
with required status checks — the commit is built with `commit-tree` and has never been through
CI. Measured against this repository's `main` on 2026-09-16:

```
remote: error: GH006: Protected branch update failed for refs/heads/main.
remote: - Changes must be made through a pull request.
remote: - 13 of 13 required status checks are expected.
 ! [remote rejected]  … -> main (protected branch hook declined)
```

The command reports `failed` with the server's reason and does not retry. That refusal is why
`/keel:ship` lands onto the pull request instead.

### The untracked copy

git will not pull over an untracked file, **even one byte-identical to the file arriving** —
measured — so a lesson left in the working tree after landing would stop the next `git pull`
there with *untracked working tree files would be overwritten by merge*. After `landed` or
`already-landed` the command removes that copy, but only when its bytes equal the committed
blob; one edited after it was written is kept, and so is one the checkout **tracks** — after
`git pull` the landed lesson is in the index, every same-bytes check passes on it, and a
re-run that found it `already-landed` would otherwise have deleted a tracked file. `local_copy` in the JSON says which:
`removed`, `kept` or `absent`. A re-run that finds the copy already gone, and the path already
on the target branch, reports `already-landed` rather than a missing artifact.

### Safety

The landing commit is composed from the base branch's own tree objects, and the command
verifies that the finished commit differs from its parent by **exactly** the artifact path
before pushing. A commit that touches anything else, or a diff that cannot be read at all,
is refused rather than pushed. The diff is read with `--no-renames`, so a deletion cannot
pass as a rename into the lesson, and the tree listing is split on NUL alone, so a sibling
whose name holds a newline stays in the rebuilt tree (#1219).

**What it builds on is named in full.** The fetch writes
`refs/remotes/<remote>/<branch>` by name and the landing resolves exactly that ref, never the
short `<remote>/<branch>`: git resolves a short name through `refs/tags/` and `refs/heads/`
first, so a tag or local branch literally named `origin/<branch>` — a tag arrives unasked
with a fetch of any remote whose history carries it — would have been the base, and the
one-file check, comparing against the same base, would have agreed. With `--write --onto`
the branch must also still be at the pull request head the lesson was written for; if it
moved, the landing reports `failed` and pushes nothing (#1219).

The ref is resolved with `git show-ref --verify`, which matches that exact ref or nothing:
`git rev-parse` still falls back through `refs/tags/` and `refs/heads/` for a full name that
does not exist, so a local branch literally named `refs/remotes/origin/main` would answer for
a missing tracking ref (measured). And `--remote` must name a **configured** remote: git
reads an unknown name as a path, so with no `origin` remote a repository committed at
`<checkout>/origin` would have been fetched from and pushed to, running its hooks. The
landing reports `failed` (`no remote named 'origin' is configured`) instead (#1223).

An artifact path that is absolute or climbs out of the checkout (`../x`, `/etc/x`, `C:\x`,
`~/x`) is refused, not normalised — this command's whole job is to push to a shared branch.
The refusal is tested on the path as written **and** on the path after backslashes become
slashes, because those disagree: `\etc\hostname` is drive-relative rather than absolute, so
no flavour of `PurePath` calls it anchored, and the rewrite then turns it into `/etc/hostname`.

The path must also be **inside the configured sink**, not merely inside the repository.
The sink's `path` is a template, and only the directory-shaped placeholders are resolvable
here: `{owner}`, `{repo}`, `{base_branch}` and `{pr}`. One that still holds `{date}`,
`{slug}` or `{fingerprint}` after those are filled in names a place nobody can point at, so
the landing refuses it rather than guessing — matching such a component as a wildcard was
tried and is not a boundary at all: a sink of `{date}` makes the first component match
anything, so `config/private.env` is "inside" it. Per-run placeholders belong in `filename`.
A sink of `.` is refused for the same reason: it names the whole checkout.
Every other test here asks whether git could address it, and the answer is yes for
`config/private.env` as much as for a lesson — so a ledger record naming one would have
fast-forwarded the shared base branch with it, and the exactly-one-file check downstream
would have agreed, because it *was* exactly one file. Containment is compared by path
component, so a sibling directory whose name merely begins the same way
(`.keel/learning-notes/`) is outside.

Containment is also checked on the **resolved** path, not only on its spelling: `git
hash-object` follows symlinks, and the exactly-one-file check downstream counts paths in the
finished commit rather than where their bytes came from — so a link inside the sink would
have published whatever it pointed at to the base branch under a lesson's name. The resolved
path has to be inside the **sink**, not merely inside the checkout: an untracked `.env`
beside the code is in the repository, and a checkout-wide test says yes to a link to it. A
sink configured as the repository root (`path: '.'`) therefore names no directory to confine
anything to, and the landing refuses rather than falling back to the wider boundary.

### Identifying the landing commit

This is a commit keel builds and pushes itself rather than one an implementer wrote, so it
says so in a line a machine can read — which is also what the head-pin exemption reads:

```
chore(learning): record the lesson from PR #456

keel.capture-land.v1: pr=456 issue=123 path=.keel/learning/2026-09-14-pr456-....md
```

The marker **is** the schema version, which keeps it from drifting from the record it
describes and makes it greppable against the contract that defines it. The subject and the
message carry no vendor trailer: this commit lands on every consumer's base branch, and a
core command cannot know whose co-authorship to stamp on one.

### Statuses and exit codes

| `status` | exit | meaning |
| --- | --- | --- |
| `landed` | 0 | the lesson is on the target branch — the pull request's own with `--onto`, else `<remote>/<base_branch>` |
| `already-landed` | 0 | that exact content is already there — with `--write`, a landing already put this pull request's lesson on it; nothing was written or pushed |
| `not-required` | 0 | the sink is outside the checkout, so git never sees it |
| `no-artifact` | 0 | this run captured nothing to land — with `--write`, the policy writes no document, or this one duplicates a lesson already durable |
| `would-land` | 0 | `--dry-run` |
| `contended` | — | a single attempt's outcome, never the command's: the branch moved, so the next attempt rebuilds |
| `failed` | 1 | the lesson was not landed; `detail` carries the reason — the last push's own, or with `--write` the read or write that failed — and no lesson `--write` wrote is left behind |

The five non-`failed` statuses exit 0 on purpose: a capture that had nothing to do must
not fail the ship. `/keel:ship` runs the landing at s10, **before** the merge, and treats
`failed` as fail-soft too — a lesson that did not land is recorded in the closure and does
not hold back the work it describes, so the merge goes ahead and nothing is rolled back.

## `keel capture-verify <project.yaml> [--merged-pr <N>] [--from-transport] [--json]`

Verify that merged PRs have exactly one valid capture marker in the configured run ledger.
Missing, invalid, or duplicate markers make the command exit non-zero.

"One" is counted on the head the capture was recorded against — the last record carrying a
marker — not across every head the pull request ever had (#1157). A marker left on a
superseded head is not a duplicate of the merged head's, and a record that never reached
capture (`--capture-status not-run`) carries no marker and does not move which head is
counted.

```bash
keel capture-verify .keel/project.yaml --root . --merged-pr 456 --json
```

### Reconcile cross-checks (GAP-8 hardening)

Passing `--merged-pr` alone is the offline back-compat path: the merged set is trusted and
only marker presence/validity is checked. To stop an agent from silently dropping a merged PR
from capture accounting by omitting it from the args, derive the authoritative merged set from
the transport instead:

```bash
keel capture-verify .keel/project.yaml --root . --from-transport --merged-since 2026-06-01 --json
```

`--from-transport` lists merged PRs from the host (`gh pr list --state merged`, narrowed by
`--merged-since`). `--merged-pr` still works and is *added* to the derived set (the union is
verified, so an explicit override can only widen, never shrink, the checked set).

When the transport query errors, the report sets `merged_pr_source.transport_failed: true`,
the status becomes **`transport-unavailable`** with `certified: false`, and the command exits
non-zero. This is not a failure of the PRs it *did* check — it is a refusal to certify. A
failed query leaves the derived set empty, so the union degenerates to exactly the
`--merged-pr` list the caller supplied, and the anti-shrink guarantee above evaporates: an
un-captured PR simply disappears from the accounting. An audit that could not observe must
say so rather than render like a clean one.

When the merged set is derived (or any reconcile input is supplied) three additive checks run:

- **missing-marker** — a merged PR with no valid capture marker in the ledger.
- **applied-without-artifact** — an `applied` capture lacking a durable artifact reference
  (recorded via `keel ship --capture-artifact <path|hash>`). `deferred`/`skipped` need none,
  and neither does a record whose `capture.artifact_scope` is `machine` — see the note below.
- **reviewer-count-mismatch** — the ledger's `actors.reviewers` count exceeds the evidence-side
  review-verdict count for that PR — the reviewers whose latest verdict approves, as
  `evidence-verify` counts them (#1426). Per-PR verdict counts come from the transport when deriving
  live, or from `--verdict-count PR=N` fixtures offline; a PR with no known count is advisory.

The reconcile also reports **notes**, which are listed beside the findings in both the human
and `--json` output and never fail the command:

- **applied-elsewhere** — an `applied` record whose `capture.artifact_scope` is `machine`,
  meaning this project's sink writes outside the checkout. Such a run legitimately has no
  artifact to name here: a later duplicate drops the absolute path it cannot read rather
  than recording one that resolves to nothing. Reported as a note so the absence is
  *visible* without being counted as the missing-file finding it is not.

Offline fixtures for deterministic runs: `--merged-prs-json <file>` (a JSON array of
`{"number": N}`) substitutes for the transport query, and `--verdict-count PR=N` supplies
evidence-side counts. Any reconcile finding makes the command exit non-zero in addition to the
base marker semantics; a note never does.

## `keel capture-reconcile <project.yaml> --merged-pr <N> [--json]`

Plan idempotent post-merge recovery actions for merged PRs whose capture marker, closure
summary, or linked issue closeout is incomplete. Reconcile is a recovery plan, not a second
implementation path: it never reopens work, pushes code, or merges PRs.

```bash
keel capture-reconcile .keel/project.yaml --root . --merged-pr 456 --json
keel capture-reconcile .keel/project.yaml --root . \
  --merged-pr 456 --linked-issue 456=123 --capture-capability available
```

The JSON output lists exact actions an adapter may apply after its transport and consent
checks: `emit-capture-marker`, `run-capture-extension`, `post-closure-summary`,
`close-linked-issue`, and `record-skip`. Allowed skip markers include
`skipped:capability-unavailable`, `skipped:no-policy`, and `skipped:recursion-guard`.
`policy_pack.capture.mode: marker-only` plans an `applied` core marker without requiring a
project capture extension. Ambiguous linked issues or invalid/duplicate existing markers
block the plan instead of guessing.

## `keel close-reconcile <project.yaml> --issue N [--issue N …] [--root DIR] [--ledger-jsonl FILE] [--offline] [--closed] [--status-done] [--json]`

Flag issues that were closed — or labelled done — without a ledger record attesting a
merge. Closing an issue is the cheap half of the workflow and the ledger is the expensive
half; when they disagree, the issue is the one that lied.

```bash
keel close-reconcile .keel/project.yaml --root . --issue 123 --issue 124
keel close-reconcile .keel/project.yaml --root . --issue 123 --json
```

Live is the default: the issue's closed/label state is read from `gh`, and the
merge-attesting `ship_run` records come from the ledger configured under `--root`.
`--ledger-jsonl` substitutes a JSONL fixture for that read. `--offline` makes no `gh`
call at all and uses only the supplied `--closed` / `--status-done` flags, which apply to
every `--issue` — that pair is for tests and back-compat, since live mode reads
host-authoritative state. The done label comes from
`policy_pack.status_transitions.done`, falling back to keel's default.

Exit 1 on any finding (and on a missing/invalid config or an unreadable ledger); 0 when
every observed issue is consistent with the ledger.

## `keel dryrun-verify <project.yaml> --run-id ID --issue N --before-json FILE [--root DIR] [--after-json FILE] [--json]`

Assert, after the fact, that a dry run left nothing behind: no new ledger record, no new
branch, no new PR. A dry run that mutates is the one failure a dry run cannot self-report.

```bash
keel dryrun-verify .keel/project.yaml --root . \
  --run-id ship-123-rehearsal --issue 123 --before-json before.json
```

`--before-json` is a snapshot captured **before** the rehearsal:
`{"ledger_run_ids": [...], "branches": [...], "pr_numbers": [...]}`. The after-snapshot is
gathered live by default — ledger run ids from the configured ledger, branches from
`git for-each-ref`, PRs from `gh pr list` scoped to the issue's ship-branch pattern — and
`--after-json` supplies it offline instead.

The after read is **fail-closed**: a corrupt ledger or a failed `git`/`gh` read exits 1
rather than reporting a clean diff, because an empty-on-error snapshot would mask a real
leak (`after − before = ∅`). Exit 1 on any leak, 0 when the rehearsal left no trace.

## `keel evidence-verify <project.yaml> --pr <N> [--issue <N>] [--effort low|medium|high] [--team PROFILE] [--json]`

Verify that a PR has the public evidence required by the ship contract before merge.

The gate is **provenance-armed** by default: it engages when deterministic ship provenance
is present, including a ship-style issue branch (`feature/issue-*`, `fix/issue-*`, etc.),
an existing `keel.review-verdict.v1` marker, a trusted `keel ship` assessment comment, a
ship-run ledger record, or the legacy `evidence_gate_label` knob (default `keel:ship`).
The assessment comment is provenance only; it does not satisfy any required evidence item.
A hand-authored PR without ship provenance reports `enforced: false`, `required: 0`,
status `pass` (exit 0). The only disarm path for ship provenance is the operator-applied
waiver label `keel:evidence-waived`, which is reported in the check output. When enforced,
the verifier is fail-closed and accepts only durable GitHub artifacts:

### Phases — `--phase {pre-merge,post-merge,all}`

Evidence is required in the phase that *produces* it, mirroring the step mapping
`stepverifier` already applies:

| phase | items | produced at | checked by |
|---|---|---|---|
| `pre-merge` | review verdicts, gating jury verdict | s7 / s8 | the s10 merge gate |
| `post-merge` | `closure-comment-pr`, `closure-comment-issue` | s11 | after the merge |
| `all` (default) | both | — | back-compat for existing callers |

The distinction is not cosmetic. The closure comment is a record of a completed ship, so
demanding it at s10 makes the backbone unsatisfiable: s10 refuses to merge without evidence
that s11 only writes after the merge. **The merge gate must therefore pass `--phase
pre-merge`**; the committed `keel-ship.yml` does. Run `--phase post-merge` once the closure
comments are posted.

An unknown `--phase` value is rejected rather than silently narrowing the requirement set.

### `--jury-vendors N` — the panel decides whether the jury gates

A gating jury is auto-enabled on tier-3, but a cross-vendor panel needs at least
`MINIMUM_JURY_VENDORS` (2) distinct vendors to produce cross-vendor consensus. Pass the
number that **actually took part** and a short panel downgrades `gating → advisory`, which
drops `jury-verdict` from the required set:

| `--jury-vendors` | jury mode | `jury-verdict` required |
|---|---|---|
| omitted | unchanged (panel not known yet) | per tier/flags |
| `0` | advisory | no |
| `1` | advisory | no |
| `2`+ | gating | yes |

**Except on a tier whose review policy is the panel** (`knobs.team`'s
`review.by_tier.<n>: jury`), where the downgrade is suppressed entirely and the verdict
stays required whatever the count. The table above describes a jury sitting *beside* a host
bench: downgrading is sound there because the bench still reviewed the change. A panel tier
has no bench behind it, so a short panel excusing itself from its own consensus record would
leave the run with the one artifact missing that says the panel was short. The shortfall is
reported instead — as `review-vendor-distinctness` from `evidence-verify`.

`0` is not a special case — it is the run where no agent returned output, which is how the
contract's "a jury that did not complete cleanly never gates" falls out of the same
comparison rather than needing its own branch.

The downgrade is recorded in the contract (`jury.downgraded`, `jury.participating_vendors`,
and the reason string), so the posted verdict can state the mode that was actually
enforced. An explicit `--jury-advisory` is *not* reported as a downgrade — it was never
gating — and `--no-jury` is untouched.

**Where the count comes from when the flag is omitted.** The verifier reads `vendors: <N>`
from a trusted, head-bound `keel.jury-verdict.v1` comment on the PR. The same comment
carries `panelists: <N>`, read the same way, which sizes the required reviewer count on a
tier whose panel *is* the review — as a **floor raised, never lowered**:
`max(declared, jury.min_vendors)`, so a verdict declaring a short panel cannot shrink what
the tier owes (see `docs/keel/evidence.md`). That is the only
channel available to a hosted runner: the run ledger and the jury artifact both live under
the gitignored `.keel/state/`, so CI can read neither, while PR comments are always
visible. `keel.artifacts.render_jury_verdict()` emits the field, inferring it from
`participants` when a count is not passed explicitly.

Precedence and failure modes:

- explicit `--jury-vendors` always wins;
- otherwise the **largest** count declared by a qualifying verdict is used, so a corrected
  re-post is not capped by an earlier partial run;
- a verdict that omits the field, sits on a stale head, or comes from an untrusted author
  is **not** read — the count stays undeclared and the jury mode is left alone. Only a
  verdict that actually states the panel size may relax the gate;
- a non-numeric or negative value is rejected the same way;
- **and a run that resolved no head reads no count at all** (#1069). `--head-sha` defaults
  to unset, and offline nothing fills it in; every other evidence reader treats an unknown
  head as "do not filter", which is right where the gate is head-agnostic end to end and
  wrong here. This is the one reader whose answer can *remove* a requirement, so it takes
  the panel pins' rule — `keel.juryavail.is_pinnable_head`, an exact commit or nothing —
  and a `vendors: 1` verdict posted against an earlier head can no longer make the current
  head's jury advisory. `panelists:` deliberately keeps the permissive reading, because
  `max(declared, jury.min_vendors)` can only ever raise the bar.

`0` is a real answer, not a missing one: it is the run where no agent returned output, and
it must downgrade rather than read as "unknown".

This lives in core rather than in adapter prose on purpose: the evidence gate derives its
`jury-verdict` requirement from `jury.mode`, so a mode that ignores the real panel makes
the gate demand a verdict the jury step would decline to treat as gating.

### `--require-armed`

With the gate unarmed there are no requirements, so the report passes having verified
nothing — and a green `keel evidence (required)` check cannot be told apart from one that
never evaluated anything. `--require-armed` turns that state into a blocking `gate-unarmed`
finding (exit 1) instead.

This matters because three of the arming signals depend on artifacts that may not exist
yet. A PR whose branch does not match the ship-branch pattern falls through to the
assessment comment, so whether the gate evaluates anything depends on job ordering — which
is why the `evidence` job in `keel-ship.yml` declares `needs: ship`.

The operator waiver label is unaffected: it disarms deliberately and still reports `pass`,
which is the point — an explicit operator act stays distinguishable from arming by accident.

- a `keel.closure-comment.v1` closure marker on both the PR and linked issue, posted by a
  trusted GitHub actor. **Closure fidelity:** when a `ship_run` ledger record exists for the
  PR, the posted closure body must match the canonical render of that record
  (`keel.closure.render_closure_comment`) after whitespace normalization; a marker-bearing
  but contradictory or stale body fails with reason `closure comment does not match the
  ship_run ledger record`. Multiple closures pass when **at least one** matches the ledger
  (so a corrected re-post supersedes a stale one). With no ledger record for the PR, the
  closure check stays marker-only (back-compat);
- the required count of distinct posted s7 reviewer verdicts from PR comments or reviews
  carrying `keel.review-verdict.v1`, `reviewer: <stable-id>`, and the current
  `head: <sha>` (formal PR reviews may use GitHub's review `commit_id` as the head
  binding), posted by a trusted GitHub actor. **A verdict counts only when it approves**
  (#1426): the first word of its first `Verdict:` line, read case-insensitively, must be
  `APPROVE`, `LGTM` or `PASS` (`APPROVE — minor nits` approves). Each reviewer is judged by
  their **latest** verdict at the head (or a head it covers), ordered by when it was posted —
  so requesting changes and then approving counts, and approving and then requesting changes
  does not. A reviewer whose latest verdict does not approve — `REQUEST_CHANGES`, `COMMENT`,
  `ABSTAIN`, an unknown word, or no `Verdict:` line — is a blocking
  `review-verdict-not-approved` finding naming the reviewer and head, so a rejection holds the
  merge rather than being outvoted by another reviewer's approval. A verdict must also **name something
  concrete**, or it is refused as a receipt (#926). That refusal blocks only when the
  insubstantial verdict is the reviewer's latest among the verdicts that answer for this
  head and it is pinned to the current head (#1590): verdicts are grouped by reviewer and
  ordered by comment time, and the count uses the pull request title, so a verdict that
  only restates the title does not count on the current head or a covered ancestor. An
  older insubstantial verdict that a newer one from the same reviewer answering for this
  head replaces, or one pinned to an earlier head, is a note (`notes` on the report) and
  does not block. A later verdict pinned to some other commit does not clear a thin verdict
  on the current head. The required count still needs that many substantial verdicts on the
  current head. The same check runs in
  `keel review --live` and `keel ship --pr N`, before merge. Concrete means an anchor — a path, a
  `file.py:42`, a backticked token, or a called `module.function()` — or two of the
  unbackticked forms (a bare filename, a dotted `module.symbol` carrying an
  underscore or a capital, a lowercase `snake_case` identifier), or a free-form
  "Checked X, Y and Z" clause. What #1106 changed is that an unbackticked name is
  *read at all*: before it, `cache.cache_key` and `evidence.py` counted for
  nothing, so a review naming eleven symbols in plain prose was refused as naming
  none. They count now — but as **corroborators**, two of which are needed,
  because `Node.js` and `evidence.py` are spelled the same way and one of either
  is as likely a mention as a reference. What still makes a *single* token enough
  is the author pointing at it: backticks, a slash and an extension
  (`src/keel/evidence.py`), a `:line`, or the parentheses on
  `module.function()`. Verdicts may additionally carry
  `vendor: <id>` / `model: <id>` provenance; with `--require-distinct-vendors` (or the
  `evidence_require_distinct_vendors` knob) the verifier requires each required verdict to
  declare a vendor and that no two share one — a missing or duplicate vendor fails with a
  blocking `review-vendor-distinctness` finding. This check is jury-agnostic: it reads only
  the verdict provenance fields and takes no dependency on any review vendor;
- a posted jury verdict carrying `keel.jury-verdict.v1` and the current `head: <sha>`
  when jury is enabled in gating mode, posted by a trusted GitHub actor, **whose consensus
  approves** (#1429): the first word of its `AI Jury verdict:` line must be `APPROVE`, `LGTM`
  or `PASS`. The latest such comment at the head is the panel's word; one that does not
  approve leaves `jury-verdict` unsatisfied and raises a `jury-verdict-not-approved` finding
  naming the consensus and head — blocking when the jury verdict is required, `minor` for an
  advisory or deferred panel. The `vendors:` / `panelists:` readers that size the panel keep
  reading presence. With `team.jury.comment_consensus` on, a qualifying `COMMENT` satisfies it
  too, and the report's `comment_consensus` record (`applied`, `reason`, `head`,
  `required_approvals`, `approvals`, `minors`; `null` when the rule has nothing to say) gives
  the outcome (#1570);
- at least one mandatory `agent:<vendor>` attribution label on the PR (the labels keel
  computes for the effective implementer). A missing `agent:*` label fails with a blocking
  `attribution-label` finding. When a `ship_run` ledger record exists for the PR, the label
  vendor is additionally cross-checked against the record's implementer vendor
  (`actors.implementer`, the slug before any `:model`); a contradiction (for example an
  `agent:codex` label against a `claude` implementer) fails with the same finding. With no
  ledger record (or no recorded implementer) only the presence check runs, and when PR labels
  are unavailable the check is skipped entirely (back-compat). This check engages only when
  the gate is enforced and is suppressed under `--dry-run`.
  A PR with no `model:<base>` label raises an advisory `attribution-model-label` finding
  (`minor`, never blocking; #1504). It is not blocking because `keel attribution` writes no
  `model:` label for an implementer that ran without a recorded model, so a blocking rule
  would fail PRs that carry exactly what keel produced. The same presence check runs earlier,
  in `keel review --live` and `keel ship --pr N`, so the operator learns before the CI wait.

For live GitHub payloads, trusted means `author_association` is `OWNER`, `MEMBER`, or
`COLLABORATOR`. Explicitly untrusted associations are rejected even when the author type is
`Bot`, and enforced evidence rejects fixture payloads that omit `author_association`. PR
bodies, chat summaries, untrusted public comments, and the automated `keel ship`
assessment comment are never accepted as evidence.
The PR body may only be used to infer `Closes #N` when `--issue` is not supplied. In live
mode, keel reads the PR changed files and head SHA through `gh`, then derives the risk
tier, reviewer count, and jury requirement from the same project policy used by `keel ship`.

```bash
keel evidence-verify .keel/project.yaml --root . --pr 456
keel evidence-verify .keel/project.yaml --root . --pr 456 --reviewers 3 --jury --json
keel evidence-verify .keel/project.yaml --root . --pr 456 --no-jury

# The s10 merge gate: review evidence only, and refuse to pass unevaluated.
keel evidence-verify .keel/project.yaml --root . --pr 456 --phase pre-merge --require-armed

# After s11 has posted the closure comments.
keel evidence-verify .keel/project.yaml --root . --pr 456 --phase post-merge
```

`--gate-label <name>` overrides the legacy arming label for a single run,
`--waiver-label <name>` overrides the operator waiver label, and `--pr-label <name>`
(repeatable) injects PR label names that are merged with the labels read from the live PR.
A live PR fetch still runs unless an offline fixture flag (below) is also supplied. The JSON
payload reports the resolved `gate`, `gate_label`, `waiver_label`, `enforced`, and observed
`pr_labels`. The `evidence_gate_label` knob must be non-empty so legacy arming cannot be
silently disabled by an empty configured label.

A failed live fetch (for example, `gh` cannot read the PR or its labels) is **fail-closed**:
the command errors and exits non-zero rather than treating the gate as unenforced.
When a closure comment has a `### Run context` block whose host agent, transport, profile,
jury, and consent fields are all degraded (`unknown`/`off`/`none`), the verifier emits a
`run-context-empty` finding. Under enforced live evidence this is a major finding and the
verification fails; partially populated context remains accepted but visible in the closure
comment.

Use `--deferral <id|kind|all>` only for an explicit, recorded operator deferral; it applies
only within an enforced run and has no effect when the gate is unenforced. `--dry-run`
prints the contract shape without fetching live artifacts or requiring evidence; pass
`--pr-label` alongside it to preview the enforcement state a labelled PR would see. Tests and
offline CI harnesses can provide `--pr-comments-json`, `--issue-comments-json`,
`--pr-reviews-json`, `--pr-body-file`, `--changed-file`, `--head-sha`, and `--ledger-jsonl`
fixtures; the same verifier path is used either way. `--ledger-jsonl` supplies an offline run
ledger for closure-fidelity checks; without it the configured ledger under `--root` is read.

## `keel scope-verify <project.yaml> --pr <N> [--issue <N>] [--json]`

Enforce keel's branch-contamination defence: compare the implementer's **declared**
in-scope files against the live PR diff. The declared file list is the implementer's scope
contract, recorded into the `ship_run` run-ledger record by `keel ship --append-ledger`
(via repeatable `--declared-file <path>`). `scope-verify` reads the most recent ship-run
record for the PR (`latest_ship_run_for_pr`), loads the PR's changed files through `gh`, and
flags any changed file that is **not** in the declared set as **scope creep**.

The comparison itself is pure (`keel.scope.verify`): given the declared files, the diff
files, and the project's `docs_gate_paths` globs, it returns the in-scope, docs-exempt, and
scope-creep lists plus a verdict. Files matching `docs_gate_paths` (e.g. `docs/**`, `*.md`)
are always allowed extras and never count as creep. Any non-docs file outside the declared
set fails the check (exit 1) and is named in the output.

Back-compat: when no ship-run record carries a declared scope for the PR, the command is an
**advisory pass** (exit 0) with the note `no declared scope recorded`, so existing flows that
never recorded a scope are never broken.

```bash
keel scope-verify .keel/project.yaml --root . --pr 456
keel scope-verify .keel/project.yaml --root . --pr 456 --json
```

`--deferral scope-waived` (or `--deferral all`) is the operator escape hatch — it accepts
scope creep for a single run, mirroring `keel evidence-verify --deferral`. Tests and offline
CI harnesses can supply the diff and ledger offline with `--dry-run --changed-file <path>`
and `--ledger-jsonl <fixture>`; the same pure verifier path is used either way.

## `keel consent-verify <project.yaml> --pr <N> [--root DIR] [--offline] [--json]`

Close keel's consent-boundary gap (audit GAP-12). keel's consent scopes gate the CLI
*contract* an agent renders before a live run — they do not gate the side effects
themselves. Every real mutation (git push, `gh pr create`/`comment`/`merge`, label writes)
is executed by the agent directly and never passes a consent check, and the consent
`status`/`scopes` recorded on the ledger are whatever the agent passed. `consent-verify` is
the deterministic post-hoc reconcile that checks the side effects actually **observed** on a
PR against the scopes that were **approved**.

The reconcile is pure (`keel.consentverify.reconcile`). It maps each observed effect to its
required consent scopes through `keel.consent.side_effect_scopes` (reusing the canonical
scope vocabulary, not a parallel one):

| observed effect | required scopes | rationale |
| --- | --- | --- |
| `pr_exists` | `git`, `github` | the PR existing means a branch was pushed (`git`) and a PR opened (`github`) |
| `comment` | `github` | a comment was posted |
| `merged` | `github` | the PR was merged |
| `label` | `github` | labels were written |

Any observed mutation whose required scope is **not** in the ledger's approved consent
scopes is flagged as `mutation <kind> not covered by approved consent scopes`, and the
command exits non-zero.

The verdict has three states, fail-closed only on a real boundary breach:

- **advisory** (exit 0) — no consent record exists for the PR (a pre-consent or
  agent-self-reported PR). There is nothing to reconcile against, so back-compat is
  preserved and nothing fails.
- **pass** (exit 0) — a consent record exists and every observed mutation is covered.
- **fail** (exit 1) — a consent record exists but an observed mutation exceeds it.

A consent record is considered to exist only when the ledger's
`run_context.consent.status` is a non-blank string; the approved scopes come from
`run_context.consent.scopes`.

**A swarm cluster's pull request** ([#1400](https://github.com/berkayturanci/keel/issues/1400))
has no ship run: it was opened by a live `swarm-run` worker under the consent its run
delegated, which the run ledger records as `consent_delegation` lines (see
[swarm.md — Consent delegation](swarm.md#consent-delegation)). When the PR's ship run carries
no consent status, `consent-verify` reads the latest `consent_delegation` record of event
`pull_request` that names the PR's **number** — keel wrote that number from `gh pr create`'s
answer, so it is the PR the worker opened — and applies it **only while the PR's current head
is the commit that worker pushed** (the record's `head_sha`). The head is read from the host
(`head.sha`), or given offline with `--head-sha SHA`.

- **A head that moved** (a force-push, a commit added after the worker pushed) is work the
  delegation never covered: no delegated consent, the verdict is advisory, and
  `delegation_refused` says "the pull request's head moved since the worker pushed it".
- **An unknown head** (offline without `--head-sha`) gets the same, with the reason.
- **There is no match by branch name.** Anyone can open a PR from a fork whose branch is called
  `swarm/<swarm_id>/<cluster>`, so a branch name is not a provenance — the same reason the
  evidence gate prefers a trusted marker to a branch pattern. A cluster PR whose own
  `pull_request` record did not reach the ledger (the run warned about it) therefore gets no
  delegated consent. Matching by the ship-provenance comment's run id is not implemented
  either.

The delegated scopes are then reconciled exactly as a ship run's are. The JSON payload adds
`consent_source` (`ship_run`, `consent_delegation`, or `null` on the advisory path),
`delegation` — `swarm_id`, `cluster`, `operator`, `scopes`, `source`, `mode`,
`delegated_at`, `pull_request` and `pushed_head` — and `delegation_refused` (the reason a
delegation naming the PR did not apply, else `null`). The text output adds a `delegated by`
line, or a `delegation : not applied — <reason>` line. A ship run with a consent status still
wins: it is the record of the run that made the PR.

```bash
# A swarm cluster's PR, offline: its consent is the one its run delegated, at the head pushed.
keel consent-verify .keel/project.yaml --root . --pr 512 --offline --pr-exists \
  --head-sha "$(git rev-parse origin/swarm/swarm-20261001-0900/c1)" --json
```

```bash
# A merged PR whose consent record only approved git → fails, naming the uncovered merge.
keel consent-verify .keel/project.yaml --root . --pr 456 --json
```

The CLI does the I/O (observing PR state, comments, merged, and labels through `gh`,
fail-soft; the ledger consent record via `latest_ship_run_for_pr`) and feeds the pure
reconcile. Offline CI harnesses and tests supply the observed effects and ledger directly:
`--offline` with `--pr-exists`/`--commented`/`--merged`/`--labeled` flags and
`--ledger-jsonl <fixture>` exercise the same pure verifier path with no transport.

A live `gh`/`git` consent proxy that gates the side effects *as they happen* (rather than
reconciling after the fact) is a separate, heavier follow-up and is out of scope here.

## `keel verify-branch <project.yaml> --pr N [--root DIR] [--tolerance N] [--allow-stale-base] [--offline] [--json]`

Enforce keel's **s2 branch contract**: cut the work branch off an up-to-date
`origin/<base_branch>`, keep the work in one repo-nested gitignored linked worktree per
issue, and never mutate the operator's primary checkout. A branch cut from a *stale* local
base produces phantom diffs and wrong tier classification; edits landing in the primary
checkout contaminate the operator's tree. `verify-branch` makes that contract enforceable.

Two independent checks compose into one verdict:

- **Base ancestry** — the PR head's merge-base with `origin/<base_branch>` (read from config)
  must equal the current base tip, or sit within `--tolerance` commits behind it (default `5`;
  `0` is strict). Beyond the tolerance the branch was cut from a stale base → **stale**
  (exit 1).
- **Worktree isolation** — when run locally, the working branch must live in a *linked*
  worktree nested under the repo root. A primary-checkout edit, or a worktree outside the
  repo root, is **contaminated** (exit 1). In CI / PR-only mode there is no local worktree to
  inspect, so the isolation check is **N/A** and skipped gracefully.

The comparison itself is pure (`keel.branchscope.verify`): given the head/merge-base/base-tip
SHAs, the commit distance, and the worktree facts, it returns an `ok`/`stale`/`contaminated`
verdict with a per-check breakdown. The CLI gathers the live facts via the thin `git`/`gh`
wrappers (`merge-base`, `show-ref --verify refs/remotes/origin/<base>`, `rev-list --count`,
`worktree list --porcelain`), fail-soft — a fact that cannot be resolved becomes `None` and the pure layer
skips that check rather than hard-blocking.

```bash
keel verify-branch .keel/project.yaml --root . --pr 456
keel verify-branch .keel/project.yaml --root . --pr 456 --json
```

`--allow-stale-base` is the operator escape (consent scope `git`): it downgrades a stale-base
failure to an **advisory pass** (exit 0), recording the downgrade in the report's `note`. Tests
and offline CI harnesses can supply every fact directly with `--offline` plus `--head-sha`,
`--base-tip-sha`, `--merge-base-sha`, `--base-distance`, `--worktree-path`, `--repo-root`, and
`--linked-worktree true|false`; the same pure verifier path is used either way.

## `keel step-verify --step sN --handoff-file handoff.json --evidence-report evidence.json [--effort low|medium|high] [--team PROFILE]`

Verify a persisted step handoff before an adapter advances the ship backbone. The handoff
must be the JSON object produced by `keel.stepverifier.build_handoff`; the evidence report
must be the JSON verification block from `keel evidence-verify` (or an equivalent report
with `results`). The whole published handoff schema is checked, not a prefix of it: the
command exits non-zero when any declared field is missing, of the wrong type, or null or
blank where that field's schema entry does not permit it — naming it, as `handoff field
missing: summary` — when the status is not `complete`, when `rendered` is not the
canonical rendering of the handoff's own fields, when `provenance` is not a canonical
untrusted-output tag bound to this step, when a completed handoff does not claim the
evidence ids its step requires, or when those ids are not `ok` in the report.

Every declared field must be **present**; what varies is what it may hold. Each carries
its own `nullable` and blank rule, so `next_step` and `producer` may be `null` on a step
that has neither, while `summary` may be neither null nor blank. Omitting a key is not the
same as setting it to `null`: a producer that skips `next_step` gets `handoff field
missing: next_step`. The field list is published in the `step_verification.handoff_schema` block
of the ship contract; [command-contracts.md](command-contracts.md#the-handoff-schema-is-checked-whole)
documents each field.

```bash
keel step-verify --step s7 \
  --handoff-file .keel/run/handoffs/s7.json \
  --evidence-report .keel/run/evidence.json \
  --reviewers 2 --json
```

## `keel runcontrols EVENTS.json [--slot fixloop --action fix] [--json]`

Append one run-control event to a JSON array file and evaluate deterministic work caps:
run budget, per-step/slot caps, repeated identical actions, and alternating diff
fingerprints. `--dry-run` evaluates without writing. A hard halt exits non-zero and returns
the structured halt reason; `keel ship --run-events-file EVENTS.json` stamps the same
summary into the ship ledger record and also exits non-zero on a hard halt.

```bash
keel runcontrols .keel/run/events.json --slot fixloop --action fix
keel runcontrols .keel/run/events.json --step-cap fixloop=3 --json
```

`--provider`, `--attribution`, `--stage` and `--round` record **who** ran the event, which
is what lets the s11 closure comment attribute an escalated fix round to the seat that
actually took it. Every result — JSON and human — carries `fix_attribution`: the
implementation actor read off the `s4`/`implement` event, one record per `s9`/`fixloop`
round, and the deterministic `sentence` the closure embeds.

```bash
keel runcontrols .keel/run/events.json --slot implement --provider agy --attribution agy
keel runcontrols .keel/run/events.json --slot fixloop --round 2 \
  --provider anthropic-api --stage gate --attribution opus --json
# fix_attribution.sentence: "implemented by agy, fixed by opus in round 2"
```

`--attribution` takes the label `keel delegate run` computed (a bare string, or that
command's whole `attribution` object through `--event-json`) — never one you composed, so
the label written down and the model that ran cannot drift.

## `keel fixloop brief --findings FILE [--pr N] [--round K] [--budget N] [--unavailable PROVIDER] [--out FILE] [--cwd DIR] [--head SHA] [--issue N] [--fix-sha SHA] [--tier N] [--role LABEL] [--delegate TOKEN] [--host-agent NAME] [--timeout S] [--root DIR] [--project project.yaml] [--json]`

Route review findings back to a fixer — the s9 half of the review loop. It renders the
round's fix brief and resolves **who fixes it**, both deterministically, so two hosts
running the same round produce the same words and dispatch the same seat.

The brief groups findings by severity, anchors each on its `file:line`, carries the
reviewer's own `reproduction`, and states the re-review the push will get: a blocking
finding means a full re-review, a suggestion-only round means the narrowed one, whose
instruction (*"verify only the applied fix in commit `<sha>`; do not re-review what you
already approved"*) is rendered verbatim for the next reviewer's prompt.

`--findings` is a JSON array of findings — `severity` (required: `critical`, `major`,
`minor`, `nit`), `message`, `source`, `path`, `line`, `anchorable`, `reproduction` — or an
object with a `findings` array, so a `keel review` bundle can be passed straight through.

**Reviewer text is quoted data, never instructions.** The brief becomes the fixer's
`--prompt-file`, and findings are the one part of it keel did not write, so every
reviewer-supplied string is rendered as a blockquote: one `> ` per line (nothing a reviewer
wrote can sit at the start of a line, which is where every structural token of this format
lives), the HTML-comment opener defanged so a second brief marker cannot be forged, a
leading `#` escaped, a line reading as one of the brief's trailer keys rendered as inline
code, and the field capped — a prompt has a budget. A finding whose message carries its own
`## Rules for this round` section appears inside the quote and nowhere else.

**The project config is required.** `knobs.team.fix` is what decides whether the round goes
back to the delegate that implemented or to the host, so a config the command cannot read
is a **refusal** — `status: no-config` and a non-zero exit — rather than a silent
resolution against an empty policy, which answers "the host fixes" and is the failure this
command exists to prevent. `--project` / `--root` name it; `--no-project` is the deliberate
opt-out for a project that really has no team policy.

The fixer is the **escalation ladder** `implementer → gate → host`, a pure function of the
round, provider availability, and the budget:

| round | seat | source |
| --- | --- | --- |
| 1 | `assignment.fix` | `knobs.team.fix`, defaulting to the alias `implementer` — the provider that implemented this change |
| 2 | `assignment.gate` | `knobs.team.gate`, the mandatory second opinion |
| 3 | the host agent | the CLI driving the run |

A rung repeating an earlier one is dropped (escalating to the seat that just failed the
round is not an escalation), a provider named by `--unavailable` is skipped rather than
dispatched to, and a round past the last rung stays with the last usable fixer. The
`--budget` (default 3) is unchanged by the ladder: past it there is no fixer, and the
command **exits non-zero** (`status: budget-exhausted`, or `no-fixer` when every rung is
unavailable) so a spent loop cannot be mistaken for a round to run. A further round needs
an explicit `--budget` — that flag, not `keel ship --max-rounds`, which is the run budget.

```bash
keel fixloop brief --pr 1042 --findings .keel/run/findings.json --round 2 \
  --head "$HEAD_SHA" --issue 1016 --out .keel/run/fix-2.md --cwd "$WORKTREE" --json
```

`--json` prints the whole document: `fixer`, the `ladder` with each rung's availability,
the `hops` walked to reach this round (`start`, `round-failed`, `provider-unavailable`,
`ladder-exhausted`), the finding counts, `re_review`, the rendered `brief`, and `dispatch`
— the ready-made `keel delegate run --role fix` argv for the resolved seat. `dispatch` is
`null` for a `kind: subagent` seat: a host subagent is run by the host agent and never
reaches `keel delegate run`.

## `keel loop brief --iteration K --brief FILE --gates FILE [--out FILE] [--title TEXT] [--loop] [--max-iterations N] [--gate-output-max-bytes N] [--tdd] [--root DIR] [--project project.yaml] [--json]`

Decide one s4 loop iteration's outcome and render the next iteration's brief — the pure
half of the [s4 iteration loop](configuration.md#loop). `--brief` is the base implement
brief (a file), `--gates` is the gate report the iteration produced: a `keel run-gates
--json` document (the plan beside the outcomes), a `keel ship --json` document, a
`{"gate_outcomes": [...]}` envelope, or a bare list of outcomes. The decision is a pure
function of the iteration number, the outcomes and the policy:

| status | when | exit |
| --- | --- | --- |
| `done` | every blocking gate the loop judges passed — the loop is over, proceed to s5 | 0 |
| `continue` | a judged blocking gate failed and the budget allows another iteration — the next brief is rendered | 0 |
| `budget-exhausted` | a judged blocking gate is still red after `max_iterations` — the issue is blocked | 1 |
| `unconfigured` | a judged blocking gate **cannot judge** (`unconfigured: true` — no command, or no gate planned), at any iteration — the issue is blocked at once, since no iteration can turn it green; `decision.unconfigured` names the gates | 1 |

The loop judges the gates `keel ship` runs on the tree before a pull request exists — the
guard and test phases, of kind `command` or built-in — and that is what the packaged recipe
runs: `keel run-gates --phase s4 --phases guard,test --defer-jury --json`, whose report carries the plan beside
the outcomes. A soft gate (`on_fail: suggest` / `warn`) that failed does not hold the loop
open: it never held a merge either. An agentic gate the command runner did not execute
(`not_run`), the jury under `--defer-jury`, and a `pre-merge` gate are **deferred**: listed in
the brief and in `decision.deferred`, never counted as green, never holding the loop open —
the review, test and merge phases run them. Without that scope a project with a blocking
agentic tester could never reach `done`. An empty report is refused (exit 1): no gates
recorded is not a pass.

The rendered brief is the base brief **verbatim** plus one appended section, `## Gate output
from iteration K`, carrying each gate's outcome and its output as quoted data (blockquoted,
a leading `#` or `>` escaped, the comment delimiters defanged, trailer keys inline-coded,
each gate's output capped at `gate_output_max_bytes` of gate text with a visible marker — a
line longer than what is left is clipped, not dropped), then the rules for the iteration:
the gate run decides, one commit with subject `loop(K+1/N): <title>` (`--title` is rendered
as one backtick-free line), never weaken or delete a test, and the budget. Byte-stable for
identical inputs. A base brief that already carries the loop marker is a rendered brief
handed back by mistake, and is refused (exit 1).

**The policy is required.** `--loop` and `knobs.loop` resolve it exactly as `keel ship`
resolved it, so the published `source` is the truth: a project whose loop is off (no block,
or `enabled: false`) with no `--loop` is a refusal (`status: off`, exit 1), as a config the
command cannot read is (`status: no-config`, exit 1), rather than a loop nobody bounded;
`--project` / `--root` name the project, and `--max-iterations N` (1..10) supplies an
explicit budget for a run without a readable config. `--gate-output-max-bytes N` (at least
256) overrides the cap; both flags hold the bounds the schema holds the knob to.
`keel ship` takes the same `--max-iterations N`, so a run bounded by the flag records the
budget it actually used: it outranks both `knobs.loop` and `--loop`, publishes
`source: flag:--max-iterations`, and `--loop-iteration` is judged against it. Without the
flag each number is still judged against the project's policy, so `--loop-iteration 4=…`
under a default budget of 3 is refused as it always was. `--tdd` says the run is in
`implement_mode: tdd`, so the published `wraps` reads `implementation`.

A run whose policy is **off** publishes `max_iterations: null` in
`run_context.implement_loop`: it bounded nothing, and the field used to carry the resolved
default beside `enabled: false` while no number was being enforced.

```bash
keel run-gates .keel/project.yaml --root "$WORKTREE" --phase s4 \
  --phases guard,test --defer-jury --json > "$SCRATCH/iter-1.json"
keel loop brief --project .keel/project.yaml --root . --iteration 1 \
  --brief "$SCRATCH/brief.md" --gates "$SCRATCH/iter-1.json" \
  --title "$ISSUE_TITLE" --out "$SCRATCH/brief-2.md" --json
```

`--json` prints the whole document: `policy`, `decision` (`status`, `iteration`, `budget`,
`blocking`, `next_iteration`, `blocked`), the per-gate summary, the rendered `brief` (or
`null`), `prompt_file`, and `next_action`.

## `keel checkpoint <project.yaml> [--root DIR] [--json]`

Read the current resumable checkpoint. The default path is
`.keel/state/checkpoint.json`; projects can override it with
`policy_pack.reports.checkpoint`.

```bash
keel checkpoint .keel/project.yaml --root . --json
```

Missing checkpoints are not errors: JSON output returns `status: "missing"` and
`checkpoint: null`. Invalid JSON or unsupported checkpoint schemas are errors because
adapters must not resume from corrupted state.

Adapters that own live `ship` or `overnight` runs can write the current safe
step boundary:

```bash
keel checkpoint .keel/project.yaml --root . --write \
  --run-id "$RUN_ID" --checkpoint-command ship --step s6 \
  --target "issue #123" --issue-queue 123 --active-issue 123 \
  --branch feat/issue-123-example --worktree worktrees/issue-123 \
  --pull-request 456 --head-sha "$HEAD_SHA" --last-check ci
```

The writer replaces the previous checkpoint. It is for the active resume point, not for
append-only shipped-run history; use `keel ledger` for history.

## `keel verify-merge <project.yaml> [--root DIR] --pr N [--merge-sha SHA] [--transport auto|graphql|rest] [--json]`

Confirm a merged PR applied what was reviewed — and that nothing else rode along.
Read-only: it queries GitHub and mutates nothing.

It takes the same `--transport` as [`keel merge`](#keel-merge-projectyaml---pr-n---root-dir---method-squashmergerebase---transport-autographqlrest---dry-run---effort-lowmediumhigh---team-profile)
and reports which wire answered as `transport` in the report. Before #1175 the two reads it
depends on were `gh pr view --json`, so on a proxy-restricted runner the drift check came
back `unknown` and exited 2 — "could not look" — for every merge.

A merge succeeding is not the same as a merge applying the reviewed diff. An
`update-branch` merge commit followed by a squash-merge silently reverted unrelated
merged work twice in one day while shipping 1.8.1/1.8.2, and CI never saw it — the
reverted state was internally consistent, so every gate stayed green.

The check asks whether the merge wrote to files another PR changed **after this one
branched**, and whether any non-blank lines that an overtaking PR added — and that were
still present in the merge commit's first parent — are missing from the merge commit's
version of the file (#1511).

```bash
keel verify-merge .keel/project.yaml --root . --pr 543
keel verify-merge .keel/project.yaml --root . --pr 543 --json
```

| status | meaning | exit |
| --- | --- | --- |
| `drift` | wrote to files another PR changed after this one branched and lost added lines present in the first parent (or a shared file's patch/content was `unverifiable`) — read the diff | 1 |
| `out-of-scope` | changed files the PR's own diff did not list | 0, or 2 when `incomplete` |
| `clean` | neither, or all shared files kept every overtaking PR's surviving added lines (`clean (N shared files, 0 lost lines)`) | 0 |
| `unknown` | not merged yet, or `gh` unreadable — **not** a pass | 2 |

`drift` is a *stop and look* signal: the report lists `lost_lines` per file (`{pr, count,
samples}` with up to 3 sample lines, plus `by_pr` when multiple overtaking PRs lost lines)
and `unverifiable` / `unverifiable_prs` files (deleted, renamed, binary, files over 1 MB,
files beyond the 100-file PR page, or unreadable first-parent/merge content or patch) so a
human can judge. Survival is a line-membership heuristic comparing each overtaking PR's
added lines present in the merge commit's first parent against the merge commit (lines
removed before the merge are absent from the first parent and not counted; standalone
deletions are not verified).

`unknown` exits **2**, not 0. The status line has always said "not a pass", but the
exit code said otherwise, and the exit code is what a caller wiring this in after
s10 actually reads.

Every input the check depends on — the merge commit's file list, the pull requests
merged alongside it, and this PR's own file list — is gathered before any is judged.
A single unreadable one used to leave the check quietly downgraded to a weaker one
that still printed `clean` (#933). Now:

* a **finding survives** an unreadable input. `drift` and `out-of-scope` are answers,
  computed from inputs that *were* read, so the report keeps them — and keeps
  `overtaken` / `unexpected` / `landed_count`, which replacing it would erase — with
  `incomplete: true` added;
* the exit code still reports that something went unchecked: `incomplete` exits **2**
  as `unknown` does, because an `out-of-scope` finding says nothing about drift, and
  drift is usually what the unreadable input cost. Only `drift` keeps its own exit 1;
* the reason names **only** the questions actually left open. Saying "no conclusion
  about drift is possible" when only this PR's file list was missing is false — drift
  was checked, and found nothing.

## `keel resume <project.yaml> [--root DIR] [--live-pr-state STATE] [--live-worktree-state STATE] [--no-observe] [--json]`

Render a dry-run resume plan from the checkpoint. This command never mutates files, git,
GitHub, comments, or releases — it does read them: by default it observes the live PR
state, whether the recorded worktree still exists, and the branch's real head, instead of
being told. The flags override what is observed, for offline and fixture use.

```bash
keel resume .keel/project.yaml --root . --json                       # observes
keel resume .keel/project.yaml --root . --live-pr-state merged --json # override
keel resume .keel/project.yaml --root . --no-observe --json           # read nothing
```

`STATE` values are adapter-supplied live-state reconciliation hints:

- PR state: `unknown`, `missing`, `open`, `merged`, or `closed`
- worktree state: `unknown`, `present`, or `missing`

`status: no-checkpoint` means there is nothing to resume. `status: ambiguous` exits
non-zero and includes warnings plus the reconciliation action, for example when a
checkpoint references a PR or worktree that live state reports missing. If the PR is
already merged, the plan resumes at capture or closeout and never repeats the merge.

## `keel status <project.yaml> [--root DIR] [--live-branch NAME ...] [--live-pr N ...] [--json]`

Show the operator-facing progress snapshot for the active or most recent run. `status`
reads the resumable checkpoint and the run ledger (same paths as `keel checkpoint` and
`keel ledger`, resolved under `--root DIR`, default `.`) and renders a single
`keel.progress-status.v1` snapshot. It never mutates files, git, GitHub, or reports.

```bash
keel status .keel/project.yaml --root .
keel status .keel/project.yaml --root . --json
```

The snapshot is taken at the **last safe step boundary**, not in real time. It reports an
overall run `status` (`no-active-run`, `active`, `waiting`, `interrupted`, or `completed`),
the current run's issue, step, wait reason, PR, branch, and worktree, the next queued issue
from the checkpoint queue, ledger counts of shipped / blocked / deferred / skipped runs, and
capture-health gaps. A missing checkpoint or ledger is not an error — the snapshot degrades
to `no-active-run`/`completed` and empty counts — but an invalid checkpoint or corrupted
ledger exits non-zero, since adapters must not report progress from corrupted state.

**Orphan detection (audit GAP-13).** Pass live git/transport references with repeatable
`--live-branch NAME` and `--live-pr N` flags (an adapter supplies these from `git branch` /
`gh pr list`). The snapshot's `orphans` block flags any live branch or PR that is covered by
neither the current checkpoint nor any ledger record — the git-side of the missing-checkpoint
hazard (a PR/branch keel has no covering state for). This is **advisory**: orphans are
reported but never block. The decision is pure
([`keel.checkpoint.find_orphans`](../../src/keel/checkpoint.py)).

## `keel activity <project.yaml> [--root DIR] [--write|--done|--clear] [--command CMD] [--run-id ID] [--phase PHASE] [--status running|done|merged] [--verdict pass|blocked] [--issue N] [--pull-request N] [--note TEXT] [--host NAME] [--agent NAME] [--model ID] [--effort LEVEL] [--json]`

Read or stamp the **additive command-activity** channel — a lightweight, checkpoint-free
record per run under `.keel/activity/<run-id>.json` (path resolved under `--root DIR`,
overridable via `policy_pack.reports.activity`). The resumable checkpoint is ship-shaped
(`s0`–`s12`); most commands run in the main checkout, never checkpoint, and so are invisible
to `keel-visual`'s live board. This channel lets any command stamp its **own** `keel.flows`
phase as it advances, so non-ship runs (`triage`, `morning`, `pr-loop`, …) show up live. It
**never touches the checkpoint contract**.

```bash
# stamp the active phase as the command advances (one stable --run-id per run)
keel activity .keel/project.yaml --root . --write --command triage --run-id triage-2260 --phase classify --issue 2260
# stamp phase completion verdict (ship's phase ids are its step ids, s0–s12)
keel activity .keel/project.yaml --root . --write --command ship --run-id ship-861 --phase s8 --verdict pass
# … repeat --phase as you move through the flow …
keel activity .keel/project.yaml --root . --run-id triage-2260 --done   # mark finished
keel activity .keel/project.yaml --root . --clear --run-id triage-2260  # remove the record
keel activity .keel/project.yaml --root . --json                        # read all records
```

Stamping needs `--write`: without one of `--write`, `--done` or `--clear` the command only
lists records, whatever else it is given. `--write` validates that `--command` is a known `keel.flows` command and `--phase` one of
that command's phase ids (`build_activity_record`); records are keyed by `--run-id` (one file
each), so two commands in the same repo never clobber one another, and the run-id is slugged
to a safe filename. `--verdict pass|blocked` records the phase outcome verdict into the activity record.
`--host`, `--agent`, `--model` and `--effort` record who is driving the run (#1482): the host
(`Claude Code`, `Codex`…), the agent or delegate (`claude`, `codex`…), its model id and its reasoning effort. Each is a
short single-line string (at most 64 characters, no control characters), additive to
`keel.activity.v1` and left out of the record when not given; a later stamp that names neither `--agent` nor `--model` keeps the
values already recorded (it may change one, e.g. `--effort`). A stamp that names an `--agent` or `--model` is a new
driver: it replaces the whole identity and drops what it does not restate, so a delegate's identity does not
outlive its phase (only `--host` is always kept); re-stamp the orchestrator's own identity afterwards. Values must be
single-line, without leading or trailing whitespace. `--host` defaults to `Claude Code` when `CLAUDECODE=1` is set and the record has no host yet (the marker Claude Code puts in
its shells); no other host is detected. `keel-progress` shows them.
Every stamp keeps the record's `delegate_usage` — the token counts a hosted-API delegate
added with `keel delegate run --activity-run-id` (#1373) — so a later phase never erases them.
Stamps and delegates take a short per-record lock for the read and write, so two writers
finishing together cannot drop each other's update.
`--done` flips an existing record's status (the board fades / last-sorts /
filters it like any finished run); `--clear` removes it. With no flag, it lists every readable
record (malformed files are skipped, fail-soft). The stepped command adapters emit this
best-effort — a missing `keel activity` is skipped silently and never blocks the command.

**As of 1.6.4 you rarely call this by hand for ship.** The deterministic backbone commands
auto-stamp the board when given a `--run-id`: `keel plan` (Step 0 → first phase), `keel
run-gates` (s8), and `keel merge` (s10) — so a run shows up and advances **start → test →
merge** even if the per-phase `keel activity` calls never run. Use `keel activity` directly
to fill in the **middle** phases (s1–s7, s9, s11–s12) or for the non-ship flows that stamp
every phase as they go.

## `keel scratch-dir [--root DIR] [--no-create]`

Print the keel-owned scratch directory for transient artifacts, creating it (with its
gitignore) unless `--no-create`. Adapters wire it as `SCRATCH=$(keel scratch-dir)` so PR
diffs, issue dumps and draft prose land under `.keel/scratch` instead of the consumer's
checkout.

```bash
SCRATCH=$(keel scratch-dir --root .)
keel scratch-dir --root . --no-create      # just the path
```

Prints one line — `<root>/.keel/scratch`, relative when `--root` is (the default `.` prints
`.keel/scratch`) — and exits 0. When the directory cannot be created under that root (a
read-only or missing-permission root) it prints one error line to stderr, nothing to
stdout, and exits 1.

## `keel gc <project.yaml> [--root DIR] [--keep-activity N] [--no-scratch] [--no-activity] [--dry-run] [--json]`

Reclaim keel's own disposable runtime artifacts: empty `.keel/scratch`, prune
`.keel/activity` to the newest `--keep-activity` records (default 50). The run ledger, the
checkpoint and the locks are durable or self-bounded and are never touched.

```bash
keel gc .keel/project.yaml --root . --dry-run
keel gc .keel/project.yaml --root . --keep-activity 100 --json
```

Fail-soft by design: a failure on one tree degrades to a no-op reported under `degraded`
(and on stderr) while the other still runs — taking out the trash must never abort a
caller. Exit 1 only when the config is missing or invalid; otherwise 0, degraded or not.

## `keel morning <project.yaml> [--root DIR] [--since WHEN] [--live] [--consent-mode MODE] [--approve-scope SCOPE] [--operator ID] [--json]`

Render the standalone daily-brief contract for a project. The core owns the generic
brief shape: date/window context, deferral queue, shipped-since-last-brief and GitHub
status sections, project health provider metadata, priority sources, and report
destinations. Project-specific health commands and focus signals stay in
`policy_pack.health_providers`, `policy_pack.reports`, and extensions. Morning also
receives the structured run-ledger contract and can use `keel ledger` to read recent ship
outcomes without parsing closure comments.

```bash
keel morning .keel/project.yaml
keel morning .keel/project.yaml --since yesterday --json
keel morning .keel/project.yaml --live --approve-scope filesystem --operator "$USER" --json
```

Dry-run mode never runs project health commands and never writes reports. Missing optional
health-provider capabilities are shown as unavailable/degraded, not as a successful empty
health section. Live mode is only a preflight contract; adapters perform approved report
writes or provider execution after checking consent.

## `keel wrap <project.yaml> [TITLE] [--root DIR] [--since WHEN] [--live] [--consent-mode MODE] [--approve-scope SCOPE] [--operator ID] [--json]`

Render the standalone session-wrap contract. The core owns the generic session closeout
shape: linked-worktree and base-branch guards, configured gate source, Conventional Commit
and `Closes #N` conventions, ready PR creation requirements, session recap destination,
and the shared deferral queue. Project-specific changed-file gates and recap destinations
stay in policy packs and extensions. Wrap also receives the run-ledger contract so session
recaps can include structured ship outcomes offline.

```bash
keel wrap .keel/project.yaml --json
keel wrap .keel/project.yaml "feat: finish queue contract" --live --approve-scope filesystem,git,github --operator "$USER" --json
```

Dry-run mode never runs gates, commits, pushes, opens PRs, or writes reports. Live mode is
only a preflight contract; adapters perform approved session closeout work after checking
consent and GitHub transport support.

## `keel work-block <project.yaml> [issues…] [--root DIR] [--queue SELECTOR] [--max N] [--hours H] [--review-comments inline|summary] [--reviewers 1|2|3] [--delegate PROVIDER] [--review-delegate PROVIDER] [--effort low|medium|high] [--team PROFILE] [--target TEXT] [--dry-run] [--live] [--consent-mode MODE] [--approve-scope SCOPE] [--operator ID] [--json] [--wizard] [--wizard-answer KEY=VALUE]...`

Render the standalone daytime multi-issue work-block contract. The core owns the generic
`keel.work-block.v1` queue primitive: explicit issue numbers (processed in the order given)
or a `--queue SELECTOR` (ordered by priority then issue number), snapshotted once per session
with readiness re-checked between issues. Each item is handed off to `ship` in an isolated
branch/worktree, inheriting the operator consent scope and honoring the same capture, run
ledger, merge-lock, and merge-window contracts as a standalone ship.

```bash
keel work-block .keel/project.yaml 76 82 91 --json
keel work-block .keel/project.yaml --queue ready --max 3 --hours 6 --json
keel work-block .keel/project.yaml 76 --live --approve-scope filesystem,git,github --operator "$USER" --json
```

`--max` caps how many issues are attempted, `--hours` sets an optional time budget, and
`--review-comments` / `--reviewers` pass through to the per-issue ship handoffs.
`--wizard` / `--wizard-answer` behave exactly as they do for
[`keel ship`](#ship-wizard) — same probe, same questions, same interactivity guard. The
implementer and jury choices have no work-block flag of their own, so they are echoed in
the resolved flag set for the adapter to hand to each child `keel ship`. The contract
shares its queue primitive with `overnight`; the daytime mode lets the operator redirect
between items, while a blocked item stops the daytime block instead of continuing. Final
reporting buckets each issue as shipped, PR-open-not-merged, deferred, blocked, skipped, or
needs-input. Stop conditions include queue exhaustion, the max/time budget, an operator
pause, a consent gap, a non-ready or blocking finding, and merge-window close.


**Staffing the children (#1017).** `--delegate <provider[:model]>`, `--review-delegate
<provider>` (repeatable, positional per reviewer slot), `--effort low|medium|high`,
`--team <profile>` and `--reviewers` are resolved once for the block and handed to **every**
child `/keel:ship` — which accepts all five, so the handoff the contract publishes is one the
child really parses. `--effort` and `--team` are also accepted by `plan`, `review`,
`step-verify`, `evidence-verify` and `merge`, because a bench changes the reviewer count and
all six of those commands resolve the same review contract; pass the same values to each, or
the gate re-derives a bench the run never dispatched. The contract publishes both halves under
`session_contract.work_block.delegation`: `effective` (what the operator passed) and
`child_args` (the exact flag list to append to each handoff). `contract.assignment` shows
what those values resolve to against `knobs.team` — `lead`, `implementer`, `effort`,
`reviewers`, `review_panel`. `--team` names a [`knobs.team.profiles`](configuration.md#team)
bench; an unknown name lands in `assignment.warnings` rather than being ignored. The adapter
records the effective values in the session report.

Dry-run mode never spawns ship runs, creates PRs, merges, or writes reports. Live mode is
only a preflight contract; adapters hand the approved consent scope to each ship delegate and
keep merge-window and merge-lock enforcement shared with `keel ship`.

## `keel overnight <project.yaml> [hours] [--max N] [--review-comments inline|summary] [--reviewers 1|2|3] [--delegate PROVIDER] [--review-delegate PROVIDER] [--effort low|medium|high] [--team PROFILE] [--live] [--consent-mode MODE] [--approve-scope SCOPE] [--operator ID] [--json]`

Render the standalone overnight-session contract. The core owns the generic unattended
session shape: merge-window mode from `keel window`, ship handoff, per-issue worktree
isolation, no-night-merge policy, blocker policy boundary, priority queue shape, session
or morning report destinations, stop conditions, and the shared deferral queue.

```bash
keel overnight .keel/project.yaml 8 --max 3 --json
keel overnight .keel/project.yaml --live --consent-mode standing --json
```

It takes the same staffing flags as `keel work-block`, with the same
`session_contract.work_block.delegation` record and the same session-report requirement.

Dry-run mode never spawns ship runs, creates PRs, merges, or writes reports. Live mode is
only a preflight contract; adapters hand approved consent scope to ship/implementer
delegates and keep merge-window enforcement shared with `keel ship`.

## `keel regression <project.yaml> [--scope full|changed|since] [--since REF] [--live] [--consent-mode MODE] [--approve-scope SCOPE] [--operator ID] [--json]`

Render the standalone scan-and-file regression contract. The core owns the generic scan
shape: canonical base scan target, clean-tree preflight, read-only worktree requirement,
area fan-out source, confidence filtering, issue dedupe, issue-create lock, ship handoff,
and final report sections. Project-specific areas, labels, branch patterns, and thresholds
stay in `policy_pack.scan`.

```bash
keel regression .keel/project.yaml --scope full --json
keel regression .keel/project.yaml --scope since --since origin/main --json
keel regression .keel/project.yaml --live --approve-scope filesystem,git,github --operator "$USER" --json
```

Dry-run mode never opens issues, edits code, pushes, or merges. Live mode is only a
preflight contract; adapters perform approved issue creation after checking consent and
GitHub transport support.

## `keel review-all-day <project.yaml> [days] [--live] [--consent-mode MODE] [--approve-scope SCOPE] [--operator ID] [--json]`

Render the standalone time-window scan-and-file contract. The core owns the generic
time-window scan shape: merge-window timezone inputs, trunk plus active work branch scope,
remote-ref default, batch/fan-out threshold, file-boundary diff truncation, serious-finding
filter, exact issue title prefix, issue creation, and final report sections. Project-specific
active branch patterns, labels, and thresholds stay in `policy_pack.scan`.

```bash
keel review-all-day .keel/project.yaml --json
keel review-all-day .keel/project.yaml 7 --json
keel review-all-day .keel/project.yaml 1 --live --approve-scope github --operator "$USER" --json
```

Dry-run mode never opens issues, pushes, edits code, comments on PRs, or merges. Live mode
is only a preflight contract; adapters perform approved issue creation after checking
consent and GitHub transport support.

Example output (`keel review-all-day .keel/project.yaml` in this repository; the
`degraded opt.` line lists whichever optional capabilities the machine lacks):

```
keel review-all-day — keel  (base main)
  target        : 1 day scan
  profile       : time-window-scan
  github        : gh
  consent       : not-required-dry-run
  degraded opt. : github-mcp, parallel-subagents
  areas         : 4 configured
  dedupe        : similarity>=0.6
  writes        : issues only after consent; no code/PR mutation
  title prefix  : [review-all-day]
  note          : dry-run contract; adapters perform any approved live work.
```

## `keel run-gates <project.yaml> [--root DIR] [--tdd] [--defer-jury] [--json] [--run-id ID] [--command CMD] [--phase PHASE] [--issue N] [--pull-request N]`

Run the project's **command gates** (the `command`/`build`/`lint` Lego) under `--root DIR`
(default `.`) and report each as a structured finding. Agentic gates (review, design
parity) are not run here — this is the deterministic, runnable slice of the test step (s8).

**Concurrent execution is a library capability, not a CLI one (1.13.0+).**
`keel.gates.run_gates(..., concurrency=N)` runs independent command gates on a worker
thread pool while strictly preserving deterministic outcome ordering, fail-soft behaviour
and execution timeouts. There is no `--concurrency` flag and no `knobs.concurrency` key —
this subcommand always runs the gates serially.

**Activity auto-stamp (1.6.4+).** Pass `--run-id` and `run-gates` advances the
[keel-visual](keel-visual.md) board to the test phase (`--phase`, default `s8`; `--command`
default `ship`) — so a run moves forward on the board without the agent's per-phase
`keel activity` calls. Fail-soft and opt-in (see `keel plan`).

Each gate runs its configured shell command; a non-zero exit becomes a blocking finding
(`gate:<name>`), a zero exit a pass. The command's output tail is captured for context.

**A gate that cannot judge is a `FAIL`, never an `ok`** (#1364). A command gate with no
command, or a blank one (`" "` — `sh -c ' '` exits 0), runs nothing and fails with a
finding naming what to set (`knobs.build_gate_cmd` for `build`, `knobs.lint_cmd` for `lint`, `run:` in the file for an extension gate); `keel.gates.run_gates` re-applies that verdict after whichever
runner executed the gate, so a runner that answers "passed" for every spec cannot pass it
(a gate the runner scoped out with `--phases` is still `NOT-RUN`). A plan with **no gate
at all** — `gates: []` or no `gates:` key, with no extension or preset adding one — is
reported as one more outcome, `FAIL  gates`, with the `major` finding `no gate configured:
gates: in .keel/project.yaml plans nothing to run …`, whatever the `--phases` scope; it
used to print nothing and exit 0. Both outcomes carry `unconfigured: true` in `--json`.

**A jury that cannot run judges nothing** (#1369). With no `jury` binary on the host, or an
empty diff, the `jury` gate has nothing to judge with: it used to report `ok  jury`. Beside
another gate it stays the documented s8 no-op — it does not hold the merge — but reads
`SKIPPED  jury` with the `nit` finding `jury:not-run: jury did not run: …` naming why. When
it is the only gate planned, nothing judged the change, so it is `FAIL  jury`
(`unconfigured: true`) with the `major` finding `no gate judged this change: jury is the
only gate planned and it did not run …`; `--gate-result jury=pass` cannot clear it, since
keel executed the gate. A tier-3 merge still requires a `jury-verdict` either way.

A gate that exceeds its wall-clock limit is killed and reported as a third, distinct
outcome — `TIMEOUT` rather than `FAIL` — so a slow host does not read as a broken test.
It **still blocks**: a hanging command is a real defect. The limit is
[`knobs.gate_timeout_s`](configuration.md#gate_timeout_s) (default 600s), overridable for
one slower gate with `timeout:` frontmatter on a `command` extension.

Under `implement_mode: tdd` — or with `--tdd` for one run — the gate list also carries the
pure **`tdd-order`** gate, evaluated after all the others because its verdict includes
theirs. See [`knobs.implement_mode`](configuration.md#implement_mode).

When `gates:` lists the opt-in **`revert-check`**, it is evaluated after the others too: it
reverts each production change on the branch alone in a scratch worktree, re-runs the test
command, and fails naming every change no test notices as an assertion. It is a `pre-merge`
gate, so `--phases guard,test` reports it `NOT-RUN`. See
[`knobs.revert_check`](configuration.md#revert_check).

There are five outcome labels, and the difference between the last two matters:

| label | meaning |
|---|---|
| `ok` | the gate ran and passed |
| `FAIL` | the gate ran and failed |
| `TIMEOUT` | the gate was killed by its wall-clock limit before producing a verdict — still blocks |
| `SKIPPED` | the gate reached its runner and judged nothing — a jury that could not run, or a soft gate that errored; it does not block, and is labelled apart from `ok` because nothing was checked |
| `NOT-RUN` | **this command did not execute the gate at all** |

`NOT-RUN` is what an `agentic` gate reports here: the command-only runner does not dispatch
those, the agent does. It is deliberately not `ok` — a gate nobody ran has produced no
verdict, and recording it as a pass is what let a blocking review gate authorize a merge
without a reviewer. A `NOT-RUN` gate declared `on_fail: block` will not certify the run, so
`keel merge` refuses it; record the agent's result with
`keel ship --gate-result <id>=pass|fail` once the gate has actually been dispatched.
Reviewer checklist for changes touching command-gate execution: `spec.run` values must
remain sourced only from operator-controlled project config or extension YAML, never from
PR content, issue text, or prior agent output.

If `gates:` includes **`jury`** and the [ai-jury](https://github.com/berkayturanci/ai-jury)
`jury` CLI is installed, the jury gate runs it on the diff (`git diff base...HEAD`) and maps
its findings (file/line/severity) into keel findings (critical/major block). It also reads the
panel's **consensus** (#1436): the chair record's `verdict` in the report's `reviewers` array,
which ai-jury writes from the chair's synthesis or, under `decision: vote`, from the vote. In
gating mode a consensus that is not `APPROVE` / `LGTM` / `PASS` — `REQUEST_CHANGES` over
minors alone, `ABSTAIN` when no chair synthesis was produced, `COMMENT`, `NO_QUORUM` — fails
the gate with a `major` `jury:consensus` finding, the same set and reader the evidence gate
applies to the posted `AI Jury verdict:` line, so a gates-pass is never recorded for a panel
the merge gate would hold. A report that states **no** consensus (ai-jury before report schema
1.1, which has no `reviewers` array, or malformed ballots) fails closed in gating mode: a gating
jury has to conclude. In advisory mode a non-approving consensus is a `minor` finding and a
report without one adds nothing. Both rules hold at once — a verified major still blocks a
panel that approved.

**`keel ship` reuses the panel already posted for the head (#1437).** On a jury-panel tier s7
runs the panel once and `keel review --from-jury` posts its `keel.jury-verdict.v1` comment;
the jury gate used to convene a second paid panel at `ship --append-ledger`, whose result
nothing tied to the posted one. Now, when `gates:` lists `jury` and the run knows a pull
request (`--pr`) and a head (`--head-sha`) and its transport reads comments, `keel ship`
reads the pull request's comments with the evidence gate's fetch and takes the standing jury
verdict for that head exactly as `keel merge` does — trusted author, the marker, the head or a
head it covers, the latest posted. If one stands, the jury gate is judged from it instead of
from a new panel, by the same two rules: its consensus line must approve, and a
`critical`/`major` item in its findings summary fails it. The ledger's jury gate entry records
which happened — `source: reused` with `reused_from: {head_sha, comment_id, url}`, or
`source: ran` — and `ship --json` carries `reused_from` on the outcome. With no pull request or
head, unreadable comments, no jury verdict for that head (an older head's never counts), or a
comment keel did not render, the panel is convened as before; a read failure is never a pass.
`run-gates` writes no ledger and has no head to pin, so it does not reuse: on a panel tier
`/keel:ship` passes it `--defer-jury` at s8 instead. If `jury` is
not installed the s8 gate is a **no-op**, but that does not waive the evidence: a tier-3
merge still requires a `jury-verdict` unless the run passes `--no-jury`, and it relaxes to
advisory only when a posted verdict (or `--jury-vendors`) reports fewer than 2 vendors. That
is the default policy: off a jury-panel tier, `team.jury.mode: advisory` or `--jury-advisory`
never requires the verdict and `team.jury.min_vendors` may raise the 2; on a tier whose review
is the jury panel, no flag or short panel relaxes it, and only a probe that finds the panel
unstaffable turns that tier's jury off, under `team.jury.on_unavailable: fallback` (the
default). Its wall-clock limit is [`knobs.jury_timeout_s`](configuration.md#jury_timeout_s) (default
600s), separate from `gate_timeout_s` because a cross-vendor panel and a test suite have
unrelated runtimes.

Three outcomes mean the panel produced **no review**: an oversize diff (over 1 MB,
`MAX_DIFF_BYTES`), a run killed by `jury_timeout_s`, and a run whose output carries no
parseable verdict. All three surface a visible finding rather than passing silently —
blocking `major` in **gating** mode, non-blocking `minor` in advisory. Note `run-gates`
always runs the jury in gating mode, so all three block here; `keel ship` uses the mode
its review contract resolved. A nonzero exit that *does* carry a parseable report is a
completed review — that is how ai-jury signals "request changes" — so its findings are
used as-is.

`--json` emits the machine report the [s4 loop](configuration.md#loop) reads — `keel.run-gates.v1`:
the planned `gates` (id, kind, phase, severity) beside the `gate_outcomes` (each with `ok`,
`on_fail`, `not_run`, `unconfigured`, findings), `jury_run`, and `blocked`; the exit code is unchanged, and
the human listing is not printed. `--phases guard,test` scopes the run to what the loop
judges: a gate at another phase is reported `not_run` with its `on_fail` and its command is
never executed, so the exit code reflects only the judged gates and the loop recipe no longer
has to tolerate one. Without it every planned phase runs, which is s8. `--defer-jury`
reports the `jury` built-in `not_run` instead
of convening a panel, exactly as the command runner reports an agentic gate: the loop's
per-iteration gate run must not spend a cross-vendor panel on every iteration, and a seat
nobody staffed is never recorded as a pass. With `--run-id`, the `--phase` stamp's verdict
is the whole plan's — a failing `pre-merge` command gate included — not the loop's.

```bash
keel run-gates .keel/project.yaml --root .
```

Exits non-zero if any gate blocks (so it can be wired straight into CI).

## `keel capabilities [--root DIR] [--project project.yaml] [--for COMMAND] [--json]`

Print the runtime capability report for the current execution environment. With
`--project`, keel also evaluates the selected command's required and optional capabilities
against that report.

```bash
keel capabilities --root .
keel capabilities --project .keel/project.yaml --for ship --root .
keel capabilities --project .keel/project.yaml --for morning --root .
keel capabilities --project .keel/project.yaml --for device-smoke --json
keel capabilities --project .keel/project.yaml --for ship --json
```

Required capabilities fail with a non-zero exit before mutating work starts. Optional
capabilities are reported as degraded in human output and as `missing_optional` in JSON.
The output also includes the selected GitHub transport and any degraded GitHub operation
capabilities. See [`runtime-capabilities.md`](runtime-capabilities.md) and
[`github-transport.md`](github-transport.md).

<a id="keel-doctor"></a>

## `keel doctor [project.yaml] [--root DIR] [--offline] [--providers] [--registry FILE] [--strict] [--fix] [--approve-scope SCOPE] [--operator NAME] [--consent-mode MODE] [--json]`

Run a diagnostic pass over the installed keel and its adapter surfaces. Read-only unless
you pass `--fix`: `doctor` reads versions, markers, on-disk state, PATH, the answer of one
`gh auth status` and (with a config) the repository's labels, then classifies each check as
`ok` / `skipped` / `warn` / `fail`. A check that *could not look* — no config, `--offline`,
a `gh auth status` that timed out, or (for `policy_labels`, which needs `gh` to read the
labels) no `gh` — reports `skipped` rather than claiming `ok`, and never moves the roll-up.
Where the missing thing is itself the finding, the check does look and says so: no `gh` on
PATH is `github_cli`'s `warn`, and no agent host on PATH is `agent_hosts`'. The roll-up
`status` is the worst of the checks that did look.

```bash
keel doctor                                   # CLI, adapters, gh auth, agent hosts
keel doctor --root . --json                   # machine-readable report
keel doctor .keel/project.yaml --root .        # also check core_version, state paths, labels
keel doctor .keel/project.yaml --offline --strict
keel doctor --providers                       # which delegates are usable on this machine
keel doctor --providers --json                # providers[], registry_path, warnings
keel doctor --providers --registry ./providers.yaml   # probe a registry at another path
keel doctor projects/keel.yaml --fix \
  --approve-scope github --operator you       # create the missing labels
```

The checks are:

- **`checkout_binding`** — whether the importable `keel` is the checkout you pointed
  `--root` at. `pip install -e .` registers one source tree for the whole interpreter, so
  installing from a second checkout silently repoints every other one: imports, the test
  suite, and coverage all follow the other tree while your working directory suggests
  otherwise. A mismatch names both paths and is a `warn`, never a `fail` — running against
  a deliberately installed keel (a release, a pinned build) is legitimate. Skipped when
  `--root` is not a keel source checkout.
- **`cli_version`** — installed `keel` version vs the latest published on PyPI
  (`keel-workflow`). This is the headline check: an installed version *behind* the latest
  is a `fail` (it catches a silent downgrade). The PyPI lookup is fail-soft with a short
  timeout — when offline or unreachable, `latest` is reported as `unknown` (a `warn`),
  never a crash or a hang. Pass `--offline` to skip the lookup entirely.
- **`adapter_version`** — the `keel_version=` markers on installed adapter surfaces
  (`.claude/commands/keel/*.md`, `.agents/skills/keel-*/SKILL.md`) vs the running CLI. Any
  surface that drifts is a `warn` — run `keel update-adapter`.
- **`orphan_adapters`** — surfaces whose `command=` is no longer in the installed keel
  (e.g. a stale `ship-v2.md`); a `warn`, same scan as `keel adapter-status`.
- **`core_version`** — the `core_version` constraint from `project.yaml` (e.g. `^1.0`)
  vs the installed CLI version. An unsatisfied constraint is a `fail`. Only runs when a
  config path is given; without one it reports `skipped`.
- **`state_paths`** — existence/validity of the configured ledger + checkpoint paths.
  Advisory: a missing path is fine (reported as empty history); an invalid path is a `warn`.
  Without a config path there are no paths to look at, and it reports `skipped`.
- **`python_toolchain`** — the interpreter `knobs.build_gate_cmd` will actually run on, its
  version, and whether PyYAML imports there. For a `make` gate doctor reports an exported
  `PY`, else `python3` on PATH. It does **not** execute the project's `scripts/find_python.sh`
  (the make gate resolves its own interpreter through that script at gate time): doctor is
  read-only, and the script comes from the inspected checkout, so a diagnostic must not run
  it (#1247). When the resolver is present the reported source names it and says it was not
  run. Any other gate runs in this process, so the answer is `sys.executable`. Below
  `requires-python` (3.11) or without PyYAML is a `warn` that names the interpreter — a
  `make test` that dies with a hundred syntax errors is a 3.9 on PATH, not a regression in
  the tree. With `knobs.build_gate_cmd` unset there is no gate to run on anything, so the
  check reports `skipped` and names no interpreter.
- **`policy_labels`** — whether the labels this project declares actually exist on its
  repository. `ship` and `triage` apply `status:*` / `priority:*` / `role:*` and the
  `agent:*` / `model:*` attribution pair **by name**, and GitHub rejects a label that was
  never created — keel's own repository ran for months with every one of those labels
  missing and nothing reported it (#1021). The declared set is
  [`policy_pack.labels.*`](configuration.md#policy_packlabels) (a bare entry is qualified
  with its group, so `role: ["core"]` means `role:core`), `policy_pack.scan.issue_labels.*`,
  and the attribution vocabulary: `agent:<vendor>` for every built-in vendor plus each
  `knobs.delegate_profiles` entry's vendor, and `model:<base>` for a model a profile pins.
  A `model:*` minted from `--delegate vendor:model` or `keel delegate run --model` is
  unbounded and cannot be enumerated ahead of time, so the check does not try.
  Missing labels are a `warn` that prints the exact `gh label create` commands under the
  check; **never a `fail`**. Only runs when a config path names an `owner`/`repo`, and one
  `gh label list` is all it costs — `--offline`, no `gh` on PATH, or an unauthenticated or
  unreachable GitHub each report `skipped` with the reason.
- **`github_cli`** — whether a live run can reach GitHub: `gh` on PATH, and `gh auth
  status` succeeding (#1334). `ok` when it does. A missing `gh` is a `warn` that says to
  install it, and a failing `gh auth status` a `warn` that quotes what it said — **never a
  `fail`**, since a dry run needs no `gh`. Note that `gh auth status` exits 1 when **any**
  configured host has a bad token, so a stale GitHub Enterprise login warns here even while
  `github.com` works; the quoted output names the host. `gh auth status` goes to GitHub, so
  `--offline` does not ask it, and one that does not answer within 10 s is reported as
  unknown ("did not answer in 10s"); both are `skipped` (the PATH lookup still runs). Its
  output is never printed on success, and keel never passes `--show-token`.
- **`agent_hosts`** — which agent host CLIs are on PATH: `claude`, `codex`,
  `cursor-agent`, `agy` (#1334). A PATH lookup only — nothing is executed, so it runs on
  every invocation, `--offline` included. `ok` when at least one is found; `warn` when
  none is, since a live `/keel:ship` needs a host to drive it (one that lives only inside
  an editor is not on PATH, and doctor cannot see it). Whether each *delegate* actually
  answers is `--providers`' question, which runs `--version` against each; this check does
  not duplicate that probe.
- **`providers`** — only with `--providers`. Probes every provider keel can dispatch to:
  the built-in vendors (`claude`, `codex`, `agy`, `ollama`, `anthropic-api`, `openai-api`,
  `google-api`), every `knobs.delegate_profiles` entry when a config path is given, and every
  entry of the machine-level [provider registry](configuration.md#provider-registry). `ok`
  when at least one is available; `warn` when the registry is malformed or nothing is usable;
  **`fail`** on a registry name clash. Omitted entirely without the flag, so the default run
  stays as cheap as it was.

`github_cli` and `agent_hosts` are the last two checks, after `policy_labels`; the
existing checks keep their order. A default run on a machine with both looks like this:

```text
    OK  github_cli        gh at /opt/homebrew/bin/gh is authenticated
    OK  agent_hosts       2 of 4 agent host(s) on PATH: claude, codex
```

and under `--json` each carries its facts in `detail`:

```json
{"name": "github_cli", "status": "ok", "summary": "gh at /opt/homebrew/bin/gh is authenticated",
 "detail": {"gh": "/opt/homebrew/bin/gh", "authenticated": true, "reason": ""}}
{"name": "agent_hosts", "status": "ok", "summary": "2 of 4 agent host(s) on PATH: claude, codex",
 "detail": {"hosts": [{"name": "claude", "path": "/opt/homebrew/bin/claude"}, …],
            "found": ["claude", "codex"], "missing": ["cursor-agent", "agy"]}}
```

`--providers` prints a table under the checks — one row per provider with its transport
(`cli` · `api` · `local`), where the entry came from (`builtin` · `profile` · `registry`), its
capabilities (`tools`, `read-only`, `model`), a reason, and any models the provider lists for
itself (`agy models`, Ollama's `/api/tags`). With `--json` the same document is merged into
the report at the top level as `providers`, `registry_path`, `registry_present`, `warnings`
and `errors`.

```text
keel providers — 2 of 7 available
  registry: /home/op/.keel/providers.yaml (not present)
  yes  claude             cli    builtin  tools,read-only,model  /usr/local/bin/claude (2.1.0)
   no  codex              cli    builtin  tools,read-only,model  codex not found on PATH
   no  anthropic-api      api    builtin  model                  ANTHROPIC_API_KEY is not set in the environment
```

Every probe is time-boxed and fail-soft, and **secrets are never printed** — a hosted-API row
names the environment variable, never its value. Only the hardcoded loopback Ollama URL is
dialed; an endpoint named by config or by the registry is checked for key presence only. See
[`runtime-capabilities.md`](runtime-capabilities.md#probing-providers-keel-doctor---providers)
for the per-transport rules.

`--fix` creates the labels `policy_labels` reported as missing — the one mutation `doctor`
performs, and it runs the same `gh label create` commands the warning printed. It is gated
like every other live keel mutation: the `labels` side effect needs the **`github`** consent
scope, so `--approve-scope github --operator <name>` (or a standing `KEEL_APPROVE_SCOPE` +
`KEEL_OPERATOR`, or `automation.approved_scopes` in config) must approve it, and without
that the command refuses and exits non-zero without creating anything. Each label is
reported as it is created; a label that fails is named and the command exits non-zero
without stopping the rest.

```text
  WARN  policy_labels     2 of 18 declared label(s) missing on you/app: agent:agy, role:core
        $ gh label create agent:agy --repo you/app
        $ gh label create role:core --repo you/app
```

By default `doctor` is advisory and exits `0` (unless the command itself errors, e.g. a
missing or invalid config, or `--fix` was refused or failed). Pass `--strict` to exit
non-zero when any check is `fail` — a `skipped` or `warn` check never does that, which is
why an unreachable GitHub cannot turn a label check into a red run.

<a id="keel-delegate"></a>

## `keel delegate run --provider TOKEN --role ROLE --prompt-file FILE [--cwd DIR] [--timeout S] [--effort low|medium|high] [--model TOKEN] [--root DIR] [--project project.yaml] [--registry FILE] [--run-id ID] [--activity-run-id RUN] [--detach] [--print-argv] [--json]`

Dispatch **one** delegate and print the JSON return contract. This is the single executor
for every transport keel supports — the three built-in agent CLIs, a
`knobs.delegate_profiles` entry, a machine-level `~/.keel/providers.yaml` entry, a hosted
vendor API, an OpenAI-compatible endpoint, and a local Ollama model. Before it existed the
argv shapes, the prompt delivery, the endpoint and the return contract lived only as prose
in the adapters, so every host agent re-implemented them and the copies drifted.

```bash
# a tool-enabled implementer in a worktree
keel delegate run --provider agy:gemini-3.8-flash --role implement \
  --prompt-file brief.md --cwd ../wt-1012 --timeout 3600

# a read-only reviewer, one hosted API call
keel delegate run --provider anthropic-api:claude-opus-5 --role review \
  --prompt-file rubric.md --effort high

# a configured OpenAI-compatible profile — exactly one HTTP call through api_delegate
keel delegate run --provider openrouter --role review \
  --prompt-file rubric.md --project .keel/project.yaml
```

`--provider` takes a provider **name** or `name:model`. Resolution order is **built-in
vendor > project profile > machine registry**: a built-in always wins and can never be
redefined, the same invariant `keel validate` enforces for `knobs.delegate_profiles` and
`keel doctor --providers` reports for the registry.

`--model` overrides the model half. Either way the token is validated before use, because
it arrives per run on the command line, a lower-trust source than config — and **which
rule applies depends on where the model lands**:

| destination | accepted | why |
| --- | --- | --- |
| a subprocess argv (`cli`, `profile`), or `google-api`'s URL path | `[A-Za-z0-9._-]`, no leading dash | a stray character could read as another flag, or retarget a URL that carries an API key header |
| a JSON request body (`ollama`, `anthropic-api`, `openai-api`, `openai-compatible`) | `[A-Za-z0-9._:/-]`, no leading dash, no `..` | real ids need `:` and `/` — `qwen2.5-coder:32b`, `deepseek/deepseek-r1` — and neither can do anything inside a JSON string |

`--role` selects the invocation, not just a label:

| role | invocation |
| --- | --- |
| `review` · `gate` · `chair` | read-only / findings-only: the vendor's documented read-only mode, or a profile's `review_args` |
| `implement` · `fix` | tool-enabled: the vendor's network- and write-enabled mode |

For the three built-in CLIs the read-only invocation carries no write-enabling flag, and
that is asserted per vendor in `tests/test_delegate.py`. `claude` runs read-only under an
**allow-list** (`--allowed-tools Read,Grep,Glob`) and no permission bypass: a denylist
has to be extended every time the CLI grows a tool and is wrong in the window before
someone notices, while an allow-list refuses a new tool on the day it appears. `agy` is
the one built-in that still needs its non-interactive permission flag — `--sandbox` is
the only read-only mechanism it documents — so its promise rests on the sandbox alone.

keel cannot *enforce* read-only for an arbitrary binary, so the result reports both
`read_only` (the role you asked for) and **`read_only_backed`** (whether anything enforces
it). They differ in exactly the case that matters: `DelegateProfile.role_args` falls back
to `args` when `review_args` is unset, so a profile carrying the implementer's
write-enabling flags plans a *reviewer* with them. That run comes back
`read_only_backed: false` with a warning naming the provider — **branch on that field, not
on `read_only`.** Set `review_args` for any profile used as a reviewer; an explicitly empty
`review_args: []` is a deliberate "this CLI needs no flags to review" and counts as backed.

A `~/.keel/providers.yaml` entry takes `args` (the **implementer's** flags, applied to a
write role only) and `review_args` (the reviewer's); `args` is never a fallback for
`review_args`. A current `cursor-agent` needs `--trust` to implement and
`--trust --workspace <dir>` to review, so:

```yaml
providers:
  grok:
    transport: cli
    command: cursor-agent
    args: ["-p", "--trust"]
    review_args: ["-p", "--trust", "--workspace", "/path/to/checkout"]
```

The brief goes on stdin, which `cursor-agent -p` reads; registry entries have no
`prompt_mode`, so a CLI that only takes its prompt as an argument needs a project
`knobs.delegate_profiles` entry with `prompt_mode: arg` instead.

`keel delegate run` prints the registry's load warnings (an ignored field, a bad type) and
any name it shares with a project `knobs.delegate_profiles` entry (the project profile
wins) on stderr as `keel: warning: …` (#1508). **`--print-argv`** resolves the plan and
prints it as JSON, `argv` included, without running or recording anything (it wins over `--detach`), so you can check which flags
a seat will get. An unknown `--provider` that is the CLI of a configured entry says so:
`unknown provider 'cursor'; … did you mean 'grok'?` (#1509) — matched on the entry's
`command`, so there is no alias table to bind a product name to someone else's entry.

`--effort` is translated into each vendor's own spelling — a model suffix for `agy`,
`-c model_reasoning_effort=<level>` for `codex`, `thinking.budget_tokens` for
`anthropic-api` (with `max_tokens` raised above the budget), `reasoning_effort` for
`openai-api` and OpenAI-compatible endpoints,
`generationConfig.thinkingConfig.thinkingBudget` for `google-api`. A provider that cannot
express effort returns `effort_applied: false` with a warning rather than silently running
at its default. A provider entry may also carry its own `effort:` as a per-seat default; a
per-run `--effort` wins, and an unrecognised configured value is a warning rather than a
failed run.

The prompt is read from `--prompt-file` and delivered on the delegate's **stdin**, never on
its argv: a prompt carries the diff and the brief, and an argv is world-readable in `ps`
for the life of the process. The one exception is a profile that declares
`prompt_mode: arg`, where the operator has said the CLI requires it.

### The return contract

```json
{
  "schema_version": "keel.delegate-run.v1",
  "ok": true,
  "provider": "agy", "vendor": "agy", "model": "gemini-3.8-flash-high",
  "role": "implement", "transport": "cli",
  "text": "…the delegate's output…",
  "exit_code": 0, "duration_s": 412.6, "timed_out": false,
  "error_code": null, "error": null,
  "attribution": { "agent_label": "agent:agy", "model_label": "model:gemini-3", "system": "agy:gemini-3.8-flash-high" },
  "read_only": false, "read_only_backed": false,
  "effort_applied": true,
  "warnings": [],
  "usage": null
}
```

`usage` is the vendor's own token count for the call, as
`{"prompt_tokens": N, "completion_tokens": N}`, and `null` when the transport reported none.
Only the `api` transport fills it. It stays `null` for every CLI, profile and Ollama run, and
for a hosted response without a usable count (see [`keel cost-report`](#keel-cost-report---root-dir---json)).
A `bad-response` failure still carries it, because the call was made.

With `--activity-run-id RUN`, the counts are also added to run `RUN`'s activity record so
`keel cost-report` counts the run as measured. The document then carries one more key,
`activity_usage`, saying what happened: `recorded`; `no-usage` (the call reported no counts);
`no-record` (nothing has stamped `RUN` yet, and a count never creates a record); `no-config`;
`busy` (another writer held the record for two seconds, so nothing was written rather than
risk losing its update); or `error` (the record could not be read or written). None of these
changes `ok` or the exit code. A detached run passes the flag to its child, which records
when the call returns, so `keel delegate wait` shows `activity_usage` too.

`vendor` is the vendor **attribution** names — a built-in's own token, or a profile /
registry entry's [`vendor_label`](configuration.md#vendor-label) when it declares one.
Without that field a configured entry reports the generic `cli`, which is what made two
entries driving different makers through one binary indistinguishable here and in the
label derived from this field (#1129). `transport` is one of `cli` (a built-in agent CLI),
`profile` (any other configured binary), `api` (a hosted or OpenAI-compatible endpoint) or
`ollama`. `exit_code` is `null`
for the HTTP transports — there is no process, and a synthetic `1` would let a caller
mistake a refused API key for a crashed CLI. `attribution` is computed by
`keel.agents`, so the labels a caller writes cannot drift from what core recorded.

Every failure is **fail-soft**: `ok: false` with a machine-readable `error_code`, never a
traceback. Branch on the code, never on the message.

| `error_code` | meaning |
| --- | --- |
| `unknown-provider` · `bad-provider` | the `--provider` token names nothing keel can resolve |
| `bad-role` · `bad-effort` · `bad-timeout` | an argument keel refuses |
| `bad-run-id` | `--run-id` is not a safe run id, or the internal `--_child` run was started without one |
| `spawn-failed` | a `--detach` run's background child could not be started |
| `bad-model` · `no-model` | the model token is unsafe, or the transport needs one and has none |
| `no-prompt` | `--prompt-file` is missing, unreadable, or empty |
| `missing-binary` | the CLI is not installed |
| `nonzero-exit` · `empty-output` | the CLI ran and produced a failure, or nothing |
| `timeout` | it ran out of time (`timed_out: true`) — keel's wall-clock limit killed it (`exit_code: 124`), **or** the vendor stopped on its own timer and said so |
| `rate-limit` | HTTP 429, or a CLI that said it was out of quota |
| `no-key` · `auth` · `http` · `network` · `bad-response` | the HTTP transports' vocabulary |
| `unknown-vendor` · `bad-key` | a hosted-API delegate names a vendor keel has no endpoint for (or an `openai-compatible` profile without both `endpoint` and `api_key_env`), or its key holds characters that cannot travel in an HTTP header |
| `lost` | a detached run's process vanished, or it passed its own deadline, without recording a result |

`timed_out` means *this run ran out of time*, whichever bound it hit. `exit_code` says
which: `124` is keel's wall-clock wrapper, another non-zero code is the vendor's own timer,
and `null` with `error_code: lost` is a **detached** run that passed its deadline without
recording a result — no process left to have an exit code. `error` quotes what the vendor
said in the second case. Before #1133 only keel's wrapper set the code, so a vendor that
timed out was classified by whatever its prose happened to match.

`error_code` is decided from the vendor's **error**, never from its answer. For a
stream-json vendor that is the `status` and `error` of the final `result` frame — not its
`response`; otherwise it is stderr plus the tail of stdout. The whole transcript of a long
run is mostly the model's prose about code, and a classifier reading it will find shas,
timestamps and `file:line` references that look like status codes, and reviews that discuss
rate limiting by name. When the evidence reads as both a timeout and a quota refusal,
`timeout` wins: it is the recoverable reading, and the two send an operator in opposite
directions.

The **policy** around those codes stays with the caller (ship s4/s7), not here: this
command never retries, never falls back to the host agent, and never consults the risk
tier. The no-retry-on-`rate-limit` rule and the refuse-on-tier-3 rule are the
orchestrator's.

Exit status is `0` when `ok` is true, `1` otherwise. `--json` is accepted for symmetry with
every other keel command; the contract is JSON either way.

### Worked example: `agy` as a reviewer and as an implementer (#1517)

`agy` is the Antigravity CLI. keel talks to it in stream-json: the prompt goes in as one
NDJSON frame on stdin, and the reply's final `result` frame becomes `text`. Check the exact
command first. `--print-argv` runs nothing and records nothing:

```bash
keel delegate run --provider agy:gemini-3.8-flash --role review \
  --prompt-file review-prompt.md --cwd "$PWD" --print-argv
# "argv": ["agy", "--sandbox", "--dangerously-skip-permissions",
#          "--input-format", "stream-json", "--output-format", "stream-json",
#          "--model", "gemini-3.8-flash", "--add-dir", "<cwd>", "--print-timeout", "1800s"]
```

**Review.** Write the brief, ask for a verdict as JSON, run, and read the result:

```bash
cat > review-prompt.md <<'PROMPT'
Review the diff of this branch against main (git diff main...HEAD).
Reply with ONLY a JSON object: {"verdict": "LGTM" | "CHANGES", "findings": [...]}.
PROMPT

keel delegate run --provider agy:gemini-3.8-flash --role review \
  --prompt-file review-prompt.md --project .keel/project.yaml \
  --cwd "$PWD" --timeout 1800 > result.json
# exit status 0 when ok is true, 1 otherwise
```

`result.json` is the return contract above. For a review, branch on `ok`, then read `text`
(the model's answer), and on failure `error_code` and `error`; `usage` is `null` for `agy`,
because only the `api` transport reports token counts. `text` is the model's whole reply, so
it may wrap the JSON in prose or a code fence. Take the outermost `{ … }`:

```bash
python3 - <<'PY'
import json
r = json.load(open("result.json"))
if not r["ok"]:
    raise SystemExit(f"{r['error_code']}: {r['error']}")
text = r["text"]
verdict = json.loads(text[text.index("{"): text.rindex("}") + 1])
print(verdict["verdict"], len(verdict.get("findings", [])))
PY
```

If `text` holds no parseable JSON, treat that as no verdict, never as an approval.

**Implement.** The same command with `--role implement` (or `fix`), and the worktree as
`--cwd`:

```bash
keel delegate run --provider agy:gemini-3.8-flash --role implement \
  --prompt-file brief.md --cwd /abs/path/to/worktree --timeout 3600
```

What `agy` is allowed to do depends on the role, exactly as `keel delegate run` plans it:

| role | flags keel passes | what that means |
| --- | --- | --- |
| `review` · `gate` · `chair` | `--sandbox --dangerously-skip-permissions` | `read_only: true`. The sandbox is the only read-only mechanism `agy` documents, so keel reports `read_only_backed: true`. keel does **not** verify that the sandbox confines `agy`, so do not treat it as a guarantee: check `git status` afterwards if a stray write would matter. |
| `implement` · `fix` | `--dangerously-skip-permissions` (no `--sandbox`) | `read_only: false`, `read_only_backed: false`. `agy` runs tools without asking and may edit files and run commands. |

In both roles `--dangerously-skip-permissions` is there so an unattended run does not stop at
an approval prompt. When `--cwd` is an absolute path keel adds `--add-dir <cwd>`, which is
what makes `agy` edit that directory instead of its own scratch copy; a relative `--cwd`
omits the flag and the result carries a warning, so pass an absolute path. keel never
commits, pushes or opens a pull request for the delegate: the orchestrator reads the diff
and does that.

**A long review: `--detach`.** Start it in the background, then poll or block:

```bash
keel delegate run --provider agy:gemini-3.8-flash --role review \
  --prompt-file review-prompt.md --cwd "$PWD" --timeout 3600 \
  --detach --run-id review-1517 --root .
keel delegate status --root .
keel delegate wait review-1517 --root . --timeout 3600 > result.json
```

`wait` prints the same result document (see the section below), so the extraction above works
unchanged.

**Quota exhaustion.** When `agy` reports it is out of quota, the run comes back fail-soft:

```json
{"ok": false, "text": "", "error_code": "rate-limit",
 "error": "agy exited 1: … quota exceeded …", "exit_code": 1, "timed_out": false}
```

`error_code: rate-limit` is decided from `agy`'s own final error (phrases such as `quota
exceeded`, `resource_exhausted`, `usage limit`), and `error` quotes the tail of its output.
keel does not retry it: wait-out-a-window is not a retry. A caller should not re-run the same
seat, and should fall back to a different seat (another vendor, or the host agent) for that
review. `timeout` is the opposite case (retry now, with more time), and `timeout` wins when
the output reads as both.

## `keel delegate run … --detach` / `keel delegate wait RUN_ID [--timeout S]` / `keel delegate status`

A delegated implementation runs for tens of minutes; a host LLM's turn does not. `--detach`
starts the same run as a background child in its own session and returns immediately:

```bash
keel delegate run --provider agy:gemini-3.8-flash --role implement \
  --prompt-file brief.md --cwd ../wt-1012 --detach --run-id impl-1012 --root .
keel delegate status --root .
keel delegate wait impl-1012 --root . --timeout 3600
```

The state file `.keel/state/delegate/<run-id>.json` is **authoritative** — `{run_id,
provider, role, started_at, timeout, deadline_at, status: running|done|crashed, result}`,
alongside three sidecars: `<run-id>.out` (the child's stdout and stderr), `<run-id>.pid`
and `<run-id>.crashed`.

**The record is written by the child alone.** The parent writes it once, *before*
spawning — so a `wait` issued immediately afterwards always finds a file — and never
touches it again; the pid goes to its own file, and a reaper that concludes a run is gone
writes the crash marker rather than editing the record. Every one of those would otherwise
have been a read-check-write on a file another process can replace at any instant, which
no guard fixes: the child's terminal record can land between the read and the write, and
`running` goes back over the result the caller is waiting for. Reads compose the four
files, with the child's own `done` always winning over a crash marker — a marker says
"this looked abandoned", a `done` record says "the delegate answered". Because the
*result* only ever comes from the record, it survives the caller exiting, the session
ending, and a reboot. `.keel/state/` is gitignored, so nothing here is ever committed.

A `--detach` whose plan cannot be made (an unknown provider, an unsafe model) never
starts a child, but it still leaves a record: `ok: false` with the `error_code`, a
`run_id`, exit 1, the error on stderr, and a `done` state file, so `keel delegate status`
lists it as `failed` rather than reporting "no delegate runs" (#1510). Writing that file is
best-effort: on an unwritable state directory the JSON and exit code are the same but no
record is left, so `status` has nothing to list.

Reusing a `--run-id` is fine — an orchestrator naming a run after its issue will reuse it
on a retry. The pid and crash markers are cleared as the new record is written, so a
reused id inherits nothing: without that, the previous run's dead pid would pair with the
new record and the next `keel delegate status` would reap a run that started milliseconds
ago.

**Always pass `--timeout` to `run`.** It is stamped into the record as `deadline_at`
(plus a grace window for the child's final write). Together with a liveness check on the
recorded pid, that is what bounds a `wait`: a child killed outright — `SIGKILL`, an OOM
kill, a reboot — never writes anything, so without either signal the record would say
`running` forever and a `wait` with no `--timeout` of its own would block indefinitely.
Such a run is marked `crashed` and reported with `error_code: lost`, naming the `.out`
file that holds whatever the child managed to print.

`keel delegate wait` prints the same JSON contract as a foreground run. It exits `1` when
the run failed, when the run was lost, when it did not finish within `--timeout`, and —
failing closed — when the run id is unknown (`unknown-run`), so a mistyped id is an
immediate error rather than a wait that can only time out. `keel delegate status` lists the runs under the
state directory, as a table or, with `--json`, as a document, and applies the **same
liveness and deadline test** first — otherwise the view an operator opens precisely
because they are *not* waiting would be the one that never notices a killed child. A run id may
contain only letters, digits, `.`, `_` and `-`: it becomes a file name, and anything else
is refused rather than normalized.

**This is the primitive an orchestrating agent uses instead of a sleep loop.** A polling
loop burns the host's context window and cannot survive its turn ending — which is how a
live run finished three reviewers and posted none of their verdicts.

## `keel project-commands <project.yaml> [--json]`

List project-provided commands declared by `policy_pack.project_commands` or the older
`policy_pack.command_routing` compatibility map. These commands are not packaged keel
adapters; keel only exposes their metadata so wrappers and adapters can preserve local
behavior without copying project-specific command bodies into core.

```bash
keel project-commands .keel/project.yaml
keel project-commands .keel/project.yaml --json
keel plan .keel/project.yaml --command device-smoke --json
```

When `keel plan --json --command <project-command>` targets a project command, the contract
contains a `project_command` graph entry and the command's required/optional capabilities.

## `keel window <project.yaml>`

Report whether the project's **merge window** is open right now, in the project's
timezone. The window (e.g. `07:00-01:30`) is the *open* window; its complement is the
night no-merge window. A window may wrap midnight. Prints `OPEN` / `CLOSED` and the
`timezone merge_window` it evaluated; prints a notice (and exits 0) if the project sets no
window.

```bash
keel window .keel/project.yaml
# merge window OPEN  [Europe/Istanbul 07:00-01:30]
```

## `keel ship <project.yaml> [--root DIR] [--pr N] [--compound|--profile standard|compound] [--tdd] [--loop] [--loop-iteration K=SHA:pass|fail]... [--role LABEL] [--delegate PROVIDER] [--review-delegate PROVIDER]... [--effort low|medium|high] [--team PROFILE] [--dry-run] [--live] [--consent-mode MODE] [--approve-scope SCOPE] [--operator ID] [--target TARGET] [--issue-title TITLE] [--issue-body BODY] [--issue-label LABEL] [--review-comments inline|summary] [--reviewers 1|2|3] [--jury|--no-jury] [--jury-advisory] [--json] [--wizard] [--wizard-answer KEY=VALUE]...`

Run the **deterministic slice of a ship** against the current checkout and print the
assessment: how many files changed vs. the base branch, the **risk tier** (→ reviewer
count), whether the **merge window** is open, optional **CI** status (`--pr N` reads the
check-rollup through the selected GitHub transport), each gate's result, and the final
**merge decision**
(`MERGE` / `DEFER` / `BLOCK`).

With `--pr N`, `keel ship` also reads the pull request's labels and, when the evidence gate
governs the PR (the same `gate_decision` as `evidence-verify`, fed the PR's own head ref and reviews from the pulls API, its comments from the issues API, its labels
(read with `--repo <owner>/<repo>` and retried) and the ledger record; the checkout's branch is never
used, and a read that fails arms nothing; an ungoverned PR is never refused), checks attribution up front (#1504), so a missing label is found before the CI wait rather than at `keel merge`.
`--live` refuses (exit 1, the `--json` payload carries `error`) when there is no
`agent:<vendor>` label, with the exact `gh pr edit N --add-label … --add-label …` command in the message (the real
labels from `--implementer`, else from the PR's ship_run ledger record). A missing
`model:<base>` label, and any missing label under `--dry-run`, is only a warning on stderr.
The waiver label skips the check, and labels `gh` could not read skip it too. Only
presence is checked here; the vendor cross-check against the ledger stays at `keel merge`.

If `git` cannot produce the changed-file list — a shallow or single-branch clone cannot
resolve `base...HEAD` — the command prints
`changed files : UNREADABLE (git diff failed) — classified TIER-3 fail-closed` and
classifies at the strictest tier. This is a **behaviour change for that case**: an
unreadable diff used to classify as the default TIER-2, quietly asking for one fewer
reviewer and turning the gating jury off on a change nobody could see. The JSON result and
the ledger record carry `null` file counts with an explicit `unreadable` flag rather than
`0`, for the same reason. Fetch the base branch (`git fetch origin <base>`) to restore a
measured tier.

`--gate-result <id>=pass|fail` records the verdict of a gate this command cannot execute —
an `agentic` gate, dispatched by the agent rather than by keel. Repeatable. Without it such
a gate stays `NOT-RUN`, and a `NOT-RUN` gate declared `on_fail: block` blocks the merge
decision and refuses to certify the run at `keel merge`.

It may only be given for a gate keel did **not** run. Naming a gate keel executed exits 1
with `--gate-result cannot override a gate keel executed: <id>`, and naming a gate that is
not in the plan exits 1 with `--gate-result names no planned gate: <id>`. The first refusal
is the point of the flag's design: keel has a measured verdict for a gate it ran, and
letting a recorded one replace it would turn this channel into a way to certify a run whose
gates were observed failing.

This is the runnable, agent-free part of the backbone (s5 classify + s6 CI + s8 gates +
s10 merge decision). It does **not** call coding agents and does **not** perform the merge —
the live merge (s10) needs a configured runner with `git` + an authenticated `gh`.

`--live` turns the command into a live preflight gate for adapters. The command builds the
same structured contract and stops before running project gates if operator consent is
missing. `--approve-scope` can be repeated or comma-separated. Consent mode resolves as
`--consent-mode` > `KEEL_CONSENT_MODE` > project `consent_mode` > built-in `explicit`.
Trusted unattended runs may set `KEEL_APPROVE_SCOPE=filesystem,git,github` and
`KEEL_OPERATOR=automation:nightly`, or use `automation.approved_scopes` in project config
with `automation.operator`, when the resolved mode is `standing`. Env/config standing
approval requires an operator identity. Dry-run and read-only commands ignore standing
approval values. Approved live runs include a local
`consent_record` in JSON output with the approval source; secret values are never recorded.

Review and merge-gate parity is exposed through `review_merge_contract` in JSON output.
`--review-comments` selects inline or summary posting, `--reviewers` overrides the
resolved reviewer count, and jury precedence is a `knobs.team` tier whose review policy is
`jury` over `--no-jury` over `--jury` over tier-3 auto-jury over off. All six commands that
resolve this contract accept the same three flags (`keel review` included, since #1043).
**The jury flags never change the reviewer bench**, which is a pure function of config +
tier + role + `--reviewers` / `--review-delegate`: nothing makes a run *pass* the flags to
all six — keel's CI passes `--no-jury` to `evidence-verify` on every run and to
`ship`/`plan` on none — so a bench that moved with a flag would make one command require
evidence another told the adapter not to produce. On a jury-panel
tier `--no-jury` / `--jury-advisory` are recorded in `assignment.warnings` and not applied —
the panel is that tier's only review, so its verdict stays required. `--jury-advisory` keeps an enabled jury report-only. No-jury mode still
preserves the reviewer, CI, tester, merge-window, merge-lock, closeout, and capture gates.

The resolved [`knobs.team`](configuration.md#team) team is exposed as `assignment` in both
`keel plan --command ship --json` and `keel ship --json`: `implementer`, `gate`,
`reviewers[]` (per-slot `provider`/`model`/`effort`, mirrored on
`review_merge_contract.reviewers.slots`), `review_panel`, `jury`, `fix`, and `warnings`.
`--role` selects the `team.implement.by_role` seat, `--delegate` overrides the implementer
for the run, and `--review-delegate` is repeatable and positional per reviewer slot.
`keel plan --tier` resolves the assignment for a risk tier before a diff exists;
`keel ship` resolves it against the tier it classified from the real diff.

<a id="ship-wizard"></a>

### `--wizard` — the provider picker

`--wizard` is a pre-s1 front layer that collects the same options the grammar above
produces; it adds no pipeline behaviour and cannot produce a run the flags could not.
Its choices come from the probe [`keel doctor --providers`](#keel-doctor) runs, which is
the single source of truth for what is usable here — **a provider the probe did not find
is never offered and cannot be selected**, whether it is typed at the prompt or handed in
with `--wizard-answer`.

**A default is not a decision.** Only a question you actually answer becomes a flag; an
unanswered one emits nothing and the command resolves it exactly as it would have without
`--wizard`. That is what makes quick-start safe: the reviewer bench the wizard offers is
derived at a nominal tier (the real one is not classified until s5, after the wizard has
run) and the jury question opens on whatever the flags and `knobs.team` already say, so
writing those back would *override* the policy they were read from — a quick-start run on
a tier-3 change would silently pass `--reviewers 2 --no-jury`. Pressing Enter keeps the
default and passes no flag; typing a value is an explicit override.

**What the run wizard cannot express.** The probe lists providers keel can *dispatch* to,
so a `subagent:<name>` seat is not among them: on a project whose `knobs.team` names one,
the implementer question shows the first dispatchable provider as its default. Accept it
(Enter) and the policy still decides s4 — including `implement.by_role` and any
`subagent:` seat. Answer it and you get `--delegate`, which is a per-run override: it wins
over `knobs.team.implement` outright, so `implement.by_role` and `--role` no longer apply.
Answer the implementer question only when you mean to replace the policy's seat for this
run.

A configured seat this machine cannot reach is named once and then degrades to one it can.

**Interactivity guard.** With no terminal and no recorded answers the wizard is a *logged
no-op*: it prints `wizard: non-interactive context …` and the command proceeds with the
literal flags as parsed. Never a hang, never a rejection. A machine where the probe finds
nothing usable is the same logged no-op.

`--wizard-answer KEY=VALUE` (repeatable, or semicolon-separated) pre-answers questions
without prompting, on a terminal or not — which is what makes a wizard run reproducible.
A malformed pair, or one naming a choice the wizard does not offer, exits 1 before any
gate runs rather than silently running a team nobody asked for.

Supplying any answer other than `mode` implies `mode=customize`, because the first
question's own default (quick-start) would otherwise end the walk before the second
question exists. Pass `mode=quick-start` explicitly when you really do mean "ignore the
rest":

```bash
# One reviewer from claude, summary posting, everything else left to knobs.team + the tier
keel ship .keel/project.yaml --root . --wizard \
  --wizard-answer 'implement.provider=ollama;implement.model=qwen2.5-coder' \
  --wizard-answer 'review=claude' --wizard-answer 'review_comments=summary'
```

```text
keel ship --wizard — resolved
  flags : --delegate ollama:qwen2.5-coder --reviewers 1 --review-delegate claude --review-comments summary
  seats : implement=ollama:qwen2.5-coder · review=claude
```

The `seats` line restates the flags in seat form; it never carries a value the flags do
not, so there is nothing on it for an adapter to apply separately.

Note what is *absent*: no `--jury`/`--no-jury`, because the jury question was not answered,
so the tier and `knobs.team` still decide it. An answer naming a key this run never reaches
(`review.3` in a run, `implement.model` for a provider that lists none) says so
specifically, rather than being reported as a misspelling.

A run is asked **only what a run can carry**. Every question below lands on a real flag;
one whose answer no flag could carry would be decorative, and an operator who answered it
would be told one thing while the published contract said another.

<a id="ship-wizard-questions"></a>

| question | run | `keel init --wizard` | what carries it |
| --- | --- | --- | --- |
| `mode` | yes | yes | quick-start vs customize; it steers the walk, not the run |
| `implement.provider` | yes | yes | `--delegate <provider>` |
| `implement.model` | yes | yes | `--delegate <provider:model>` |
| `jury` | yes | yes | `--jury` / `--jury-advisory` / `--no-jury` |
| `review` | yes | yes | `--reviewers` + `--review-delegate`, per slot. A config asks it once per risk tier (`review.1` / `review.2` / `review.3`) and a run asks it once, because the tier is not classified until s5 |
| `review_comments` | yes | yes | `--review-comments` |
| `implement.effort` | no | yes | nothing: there is no `--effort`, and `--delegate` splits `provider:model` and stops there. It is a `knobs.team` seat field |
| `gate.provider` | no | yes | nothing: there is no `--gate`. The seat is `knobs.team.gate`, and `assignment.gate` is what the adapter dispatches at s7 |

`tests/test_wizard.py` parses that table and fails if it stops matching the planner, so a
flag that moves a question between the columns has to move the row with it.

The **jury panel** is a config answer for the same reason as the bottom two rows:
`--reviewers` takes `1|2|3` and nothing on `keel ship` spells "the panel *is* the review",
so `review=jury` is not offered in a run and is refused if passed to `--wizard-answer`. A
tier whose *policy* is the panel still resolves to it — that comes from `knobs.team`, not
from the wizard. (If a run flag ever learns to spell a panel, this is the line to revisit.)

`keel init --wizard` asks the full set, per risk tier, because a config names a bench per
tier while a run has one — see [the team step](#init-team-step).

Output is the resolved flag set, echoed back for the adapter to pass on literally:

```text
keel ship --wizard — resolved
  flags : --delegate ollama:qwen2.5-coder --reviewers 1 --review-delegate claude --review-comments summary --jury-advisory
  seats : implement=ollama:qwen2.5-coder · gate=claude (distinct from the implementer) · review=claude
```

With `--json` that echo goes to stderr so stdout carries only the contract document.

Adapters should pass the selected issue text with `--issue-title`, `--issue-body`, and
`--issue-label` before branch/worktree creation. JSON output then includes
`contract.issue_intake` and `result.issue_intake`, each carrying `blocking` (`true` only
when `--live` with explicit issue context blocks on a non-ready issue) and `enforcement`
(`enforced` or `non-blocking`). If an explicitly supplied issue is
`needs-input`, `blocked`, or `out-of-scope`, `keel ship --live` exits non-zero before
running gates or mutating code, and the intake block contains the questions or skip reason.
Dry-run runs and runs without explicit issue context record the readiness decision as
informational (`non-blocking`) without blocking execution.

```bash
keel ship .keel/project.yaml --root .
keel ship .keel/project.yaml --root . --live --json
keel ship .keel/project.yaml --root . --live --approve-scope filesystem,git,github --operator "$USER" --target "issue #123" --json
keel ship .keel/project.yaml --root . --issue-title "Add setup docs" --issue-body "$ISSUE_BODY" --issue-label enhancement --json
KEEL_APPROVE_SCOPE=filesystem,git,github KEEL_OPERATOR=automation:nightly keel ship .keel/project.yaml --root . --live --consent-mode standing --json
```

The first line, run in this repository on a branch with no changes yet, prints (the run-ledger
path is absolute; shortened here):

```
keel ship — keel  (base main)
  changed files : 0
  profile       : standard
  risk tier     : TIER-2  → 2 reviewer(s)
  review posts  : inline
  jury          : off (default)
  merge window  : OPEN
  ci            : unknown
  github        : gh
  consent       : not-required-dry-run
  intake        : needs-input (informational, non-blocking)
  run ledger    : …/keel/.keel/state/run-ledger.jsonl
  run controls  : pass
  questions     : 3
  gate build          ok
  gate lint           ok
  gate bandit         ok
  decision      : MERGE — clear to merge
  note: dry assessment; live merge (s10) needs a configured runner (git + gh auth).
```

Some lines appear only when they apply — for example `questions` when the issue intake has open
questions, `ci MISSING` for a declared workflow that never ran, `github degraded` and
`degraded opt.` for capabilities the machine lacks, `ledger append` with `--append-ledger`.

Exits non-zero when the decision is `BLOCK` (failing gates, blocking findings, or failing
CI), so it can gate a runner before it attempts a real merge. When the block comes from a
failed `on_fail: block` gate, the reason names it — `BLOCK — blocking findings from
gate(s): lint` — so the line does not read as a contradiction next to a reviewer verdict
reporting no blocking findings.

`--hotfix` marks an emergency change so it may merge **outside** the merge window (an audit
line is printed). It never bypasses failing gates, blocking findings, or failing CI.

`--json` emits the structured command contract plus a deterministic `result` record for the
dry assessment. `result.artifact_bodies` contains canonical Markdown bodies for the PR body,
issue update, reviewer verdict, jury verdict, extension result output, and the
`ship_provenance` comment a live run posts on its PR; adapters should
post those rendered bodies verbatim when available instead of hand-authoring project-specific
variants. `--dry-run` is accepted for adapter clarity; this CLI command is already
non-mutating.

### `--compound` (compound workflow profile)

`--compound` (or `--profile compound`) runs the same deterministic ship assessment through
the **compound** workflow profile. The compound profile is a first-class profile of `ship`,
not a separate command: it shares the same backbone and safety gates, but its JSON contract
carries `workflow_profile.profile: "compound"` and step overrides for compound `implement`,
`review`, `fixloop`, and `capture`.

```bash
keel ship .keel/project.yaml --root . --compound --dry-run --json
# contract.workflow_profile.profile == "compound"
# contract.workflow_profile.inherits == "ship"
```

The same compound contract is available from `keel plan` via `--profile compound`:

```bash
keel plan .keel/project.yaml --root . --command ship --profile compound --json
```

Omit the flag (or pass `--profile standard`) for the standard delivery path; use
`--compound` when the operator wants the compound-engineering flavor while retaining the same
CI, review, merge-window, merge-lock, closeout, and capture safety gates.

### `--tdd` (test-first s4 profile)

`--tdd` selects the **test-first s4 profile** for a single run; `knobs.implement_mode: tdd`
is the per-project spelling of the same thing (see
[configuration](configuration.md#implement_mode)). Like `--compound` it is a *profile*, not
a separate command: the backbone step ids are unchanged, s4 simply runs in two phases — a
test-only commit carrying the failing tests derived from the issue's acceptance criteria,
then the implementation that turns them green — and s8 gains the pure, blocking
`tdd-order` gate that verifies that commit order actually happened. The gate checks
**order and paths only**: it never runs phase A's tests and cannot report that they were
red.

```bash
keel ship .keel/project.yaml --root . --tdd --dry-run --json
# contract.implement_mode == {"mode": "tdd", "tdd": true, "source": "flag:--tdd",
#                             "phases": ["tests", "implementation"], "gate": "tdd-order"}
```

The same block is rendered by `keel plan --tdd`, and `keel run-gates --tdd` adds the gate
on its own. There is no `--no-tdd`: a project that configured the contract has said the
contract is the policy, and a flag that switched it off from a command line would make it
advisory. A `--live --append-ledger` run records `run_context.implement_mode: "tdd"` and one
`run_context.implement_phases` entry per phase with its commit and the implementer that
ran it (`--phase-implementer tests=<label>` when a phase really did run on a different
provider), which the closure comment renders as
`Implement: TDD (tests <sha> by <implementer> → implementation <sha> by <implementer>)`.
A run that does not use the profile records `implement_mode: null` and
`implement_phases: []`, and its closure comment is unchanged.

### `--loop` (bounded s4 iteration loop)

`--loop` selects the **s4 iteration loop** for a single run; `knobs.loop` is the per-project
spelling (see [configuration](configuration.md#loop)). It is a policy *around* the s4
profile, not a third profile: after each implement iteration the orchestrator runs the
command gates, green ends the loop, red starts the next iteration with the same brief plus
the gate output, up to `max_iterations`. The gate run is the judge, never the implementer's
text. Under `implement_mode: tdd` it wraps phase B only.

```bash
keel ship .keel/project.yaml --root . --loop --dry-run --json
# contract.implement_mode.loop == {"enabled": true, "max_iterations": 3,
#   "gate_output_max_bytes": 16384, "source": "flag:--loop", "wraps": "implement"}
```

The same block is rendered by `keel plan --loop`. There is no `--no-loop`, for the reason
there is no `--no-tdd`. A `--live --append-ledger` run records `run_context.implement_loop`
— the policy plus one entry per `--loop-iteration K=SHA:pass|fail` (the iteration's commit,
whether the gates passed after it, and the implementer) — which the closure comment renders
as `Implement: loop (k/N iterations: <sha> red → <sha> green)` — or, for records made while
the policy was off, `loop (k iterations recorded, policy off: …)`, since a budget the run
never had is not a denominator. A run that uses neither the knob nor the flag records
`implement_loop: null` and its closure comment is unchanged. The
records are checked before the ledger says they happened: a SHA is 7–40 hex characters, and
a number recorded twice, or past the budget while the loop is on, is refused (exit 2).

## `keel implement <project.yaml> <issue> [--root DIR] [--delegate AGENT] [--dry-run] [--live] [--consent-mode MODE] [--approve-scope SCOPE] [--operator ID] [--issue-title TITLE] [--issue-body BODY] [--issue-label LABEL] [--json]`

Render the standalone implement-step contract for one issue. This is the direct-use form of
the s4 implement step: it resolves project config, implementer routing, branch/worktree
planning, consent scopes, and the handoff target without running the full ship lifecycle.

```bash
keel implement .keel/project.yaml 76 --root . --dry-run --json
keel implement .keel/project.yaml 76 --root . --live --consent-mode standing --approve-scope filesystem,git,github --operator "$USER" --json
keel implement .keel/project.yaml 76 --root . --live --issue-title "Add setup docs" --issue-body "$ISSUE_BODY" --issue-label enhancement --approve-scope filesystem,git,github --operator "$USER" --json
```

`implement` may create branches, worktrees, commits, pushes, PRs, and comments only in an
approved live adapter run. Its contract explicitly marks standalone implement as a
non-merge path and points the next step at `ship` or `pr-loop`.
When issue context is supplied, `contract.issue_intake` applies the same readiness gate as
`ship`: non-ready issues stop before branch/worktree creation or delegation, and the
generated questions or skip reason remain machine-readable.

## `keel ci-check <project.yaml> [--root DIR] [--pr N] [--json]`

Render the standalone CI diagnostic preflight contract. `ci-check` uses the shared runtime
capability and GitHub transport resolution, declares the latest-run context and diagnostic
result shape an adapter must produce, and stays read-only: the adapter diagnosis may propose
one fix, but this CLI surface never edits, pushes, re-runs, posts comments, or merges.

```bash
keel ci-check .keel/project.yaml --root . --pr 104 --json
```

The JSON result records the configured workflow map, latest-run context shape, available
transport, supported diagnostic classifications, one-fix policy, and next-command
recommendations.

## `keel canary <project.yaml> [--root DIR] [--pr N] [--commit SHA] [--duration M] [--health-cmd CMD] [--auto-revert] [--json]`

Run the post-merge health probe and, optionally, revert on a regression. The probe is
`--health-cmd`, falling back to `knobs.build_gate_cmd`. With neither, nothing runs: the
result is `not_configured` (exit 1) and nothing is reverted.

```bash
keel canary .keel/project.yaml --root . --pr 456
keel canary .keel/project.yaml --root . --commit 0d9ad10 --auto-revert --json
```

`--pr` and `--commit` only name the target in the report, with one exception: `--auto-revert`
reverts nothing unless `--commit` names the merge commit to revert — there is no inference
from a PR number, because reverting the wrong commit is worse than not reverting.
`--duration` is accepted and currently inert: the probe runs once, and the flag is
reserved for the sustained-monitoring shape rather than pretending to implement it.

Exit 0 when the probe passes (`status: healthy`), 1 when it fails
(`status: regression_detected`, with `reverted` and `revert_commit` recording what the
rollback did) or when the config cannot be loaded.

## `keel rollback COMMIT [--root DIR] [--json]`

Atomically revert one merge commit.

```bash
keel rollback 0d9ad10 --root . --json
```

`git revert --no-edit -m 1 <sha>` first, since the target is normally a merge commit;
a single-parent revert is the fallback. If both fail the command runs `git revert --abort`
so the working tree is left clean rather than mid-revert, and reports the git output as
`error`. On success the new revert commit's SHA is reported as `revert_sha`.

Exit 0 when the revert commit was created, 1 otherwise.

## `keel stale-blockers [--root DIR] [--limit N] [--json]`

List open pull requests that deserve attention about their **stated blockers** (#1512): one
cleared, one abandoned, one that could not be checked, or one whose reference could not be read.
It reads each open PR's body for a blocked phrase (`blocked by`, `depends on`, `waiting on`,
`blocked until`, and the labels `dependency:` / `needs dependency:`; the plural `Dependencies:` is
not recognised) and for `do not merge before|until [after]|prior to` (also `dont`, `don't` with a
straight or curly apostrophe, `must not`, `should not`, `shouldn't`, `cannot`, `can't`; `this PR`,
`the pull request` or `it` may follow `merge`). Then it asks GitHub through `gh api` whether each
referenced blocker is done.

**Best-effort blocker detection.** The parser reads the recognised phrases and marks a PR `incomplete`
when it sees a reference it could not read in a phrase's zone. `all_cleared` is a best-effort hint for an
operator to look at, never a certificate: an operator must read the PR before acting. A phrase that is
not in the list is not detected at all and produces no flag of any kind: `Blocked on #5`, `Waiting for #5`,
`Stacked on #5`, `Requires #5`, `Merge after #5` and `Do not merge this PR into main until #5` are all
invisible to this command. Bodies with `\r\n` or `\r` line endings are read like `\n` ones.

- **Strict target grammar:** after a blocked phrase (`blocked by`, `depends on`, `waiting on`,
  `blocked until`, `dependency:` / `needs dependency:`), items are `#N`, `PR #N`, `PR#N`, `issue #N`
  or `pull request #N`, joined by `,`, `, and`, `, or`, `and`, `or`, `/`, `&`, `+`, or written as a
  markdown bullet list on the lines directly under the phrase (a blank line ends the list). Tag targets
  are read only after `do not merge before|until [after]|prior to` (so `blocked until v2.0` is not read
  as a tag blocker and marks the PR `incomplete: true` with `blockers: []`). A `before` target is `#N`,
  a `v`-prefixed tag (`v2`, `v1.2.0`) or a three-part version (`1.2.0`; it checks for a tag named
  exactly that, not `v1.2.0`). A tag target must end at whitespace or sentence punctuation
  (`[.,;:!?)\]}]`); any other non-whitespace continuation (such as `do not merge before v2/sdk#12`
  or `do not merge before v2.0.0@rc1`) is not read as a tag prefix and marks the PR `incomplete`.
  `5pm`, `10.30` and `2026.10.15` are not tags.
- **Zone and token accounting:** for a recognised phrase, its zone spans the rest of the line (bounded
  by any subsequent blocker phrase), or the immediately following non-blank line when the phrase ends its
  line, plus any contiguous bullet lines directly below that (a blank or non-bullet line ends the zone).
  Reference-like tokens in the zone are `#N`, foreign
  `owner/repo#N`, URLs, `/issues/N` or `/pull/N` paths, and tag-like targets. If the spans of the
  tokens captured by the strict grammar do not match the spans of the reference-like tokens in the zone,
  the PR is marked `incomplete: true` and `all_cleared` is false for it. Because the zone covers the
  entire line and any immediately following bullet lines, an unrelated reference on the same line
  (`Depends on #12. Closes #15`) or on a contiguous bullet line without a blank line before it
  (`Depends on #12` followed by `- Fixes #15`) also marks the PR `incomplete: true` (an expected false
  negative for `all_cleared`; put closing keywords on a separate non-bullet line or after a blank line).
  Incomplete PRs are listed in the report regardless of whether their parsed blockers are cleared,
  abandoned, or pending, so unread references in scanned text are surfaced for operator review. A PR
  where a blocker phrase has unreadable references and no parsed blockers is listed with `blockers: []`
  ("blocker reference could not be read").
- **Deliberately not read:** negated or historical phrases (`not`, `no longer`, `never`, `n't`,
  `nothing`, `previously`, `formerly`, `was`, or `were` — optionally followed by `currently`,
  `really`, or `yet` — immediately preceding the phrase on the same line; trailing qualifiers after
  the target such as `Blocked by #5 — no longer applies` are not read as negations), phrases with no
  reference-like token at all ("behaviour depends on the config", `Dependency: bump`, "do not merge before release"),
  phrases or headings separated from their targets by a blank line (`Blocked by\n\n#5`, `Do not merge before\n\n#5`,
  `## Blocked by\n\n- #5` — the blank line ends the zone, so no blocker is read and `incomplete` is false),
  and unrecognised phrasings (`blocked on`, `waiting for`, `stacked on`, `requires`). Note that label
  forms like `Dependency: #123` are parsed, but `Dependency: bump, see #4` sees prose and flags the PR
  as incomplete. Also ignored as non-claims: the bare noun `dependency` / `needs dependency` without a
  colon ("Upgrade dependency lodash (#123)"), `Depends on: none`, fenced code (` ``` ` or `~~~` of three
  or more characters, closed by a matching or longer fence, including inside GitHub alert blocks), inline code spans (single- or multi-backtick, including multiline spans within a paragraph) quoting a
  phrase, HTML comments, standard blockquotes (`> ...`, including nested `> >`), and text collapsed inside
  `<details>...</details>` blocks (case-insensitive, nested, or unterminated — an unterminated `<details>`
  drops through the end of the body without setting `incomplete`, so truncated bot release notes are not
  flagged and any blocker written after an unclosed `<details>` is missed).
  GitHub alert blocks (`> [!NOTE]`, `> [!WARNING]`, `> [!IMPORTANT]`, `> [!CAUTION]`, `> [!TIP]` and the
  lines quoted under them) are the author's own text and are scanned rather than stripped (fenced code
  inside an alert is still stripped as non-claim code).
- **Markdown:** `**#12**`, `_#12_`, `**Blocked by:** #12` and a link whose text is `#12` read as
  `#12` when the link is to this repository's own `#12` (a bare `/issues/12` or `/pull/12` path with no
  `owner/repo` prefix — even though GitHub resolves a leading `/` against the site root, a path without
  `owner/repo` segments cannot name another repository — `#12`, or absolute and matching `gh repo view`).
  The same label over another repository's URL (including `/owner/repo/issues/12`, `//host/...`,
  `../other/...`, `issues/12` without a leading `/`, or a path or `#N` fragment naming a different number
  than the label) is a foreign reference: `incomplete`, not resolved here.
- **States:** a PR is `cleared` once **merged** (`merged_at` timestamp); an issue once closed as `completed` (or with no
  reason, as old issues are) (`repos/{owner}/{repo}/issues/N`). A PR closed unmerged, or an issue
  closed `not_planned` or as a duplicate, is `abandoned` — reported, not counted as cleared. A
  tag is `cleared` once `repos/{owner}/{repo}/git/ref/tags/<tag>` returns `refs/tags/<tag>` and `pending` only on an
  HTTP 404 while `repos/{owner}/{repo}` itself answers. An open issue or PR is `pending`. Issue and
  PR blockers are both `kind: issue`.

**Reporting unreadable blockers.** Each distinct blocker across the scanned PRs is resolved with one
sequential `gh api` call (plus a repository probe on a tag 404) with no batching; anything that cannot
be confirmed (offline, no auth, rate limit, a 5xx, 404 on an issue, odd output) is `unknown`. A PR with
an `unknown` blocker is listed, each such entry carries a
`reason`, the report's `unknown_blockers` counts the distinct blockers that could not be read, the
text output says how many, and the command exits **2**. An empty list with exit 0 and `truncated: false`
means every blocker the command recognised was read, not that no PR is blocked.

Read-only and fail-soft. `all_cleared` is a best-effort indicator that every parsed blocker cleared
and the list is not `incomplete`; an operator must read the PR before acting on it. `--limit` (a
positive integer, default 200) caps the open PRs read; `truncated` is true, and the text says so,
only when more than that many are open. It reads through the `gh` CLI, not the selected GitHub
transport. Exit 0: every blocker on the scanned PRs was read (including when `truncated: true` —
check `truncated` or the trailing text warning for whether `--limit` capped the PR list); 1: the PR
list itself cannot be read; 2: some blocker could not be read (shared with `argparse` usage errors, so
`--json` callers should check `ok` and `unknown_blockers` in the payload rather than the exit code
alone). `/keel:stale-prs` and `/keel:morning`
run it.

```json
{"ok": true, "error": null, "truncated": false, "unknown_blockers": 0,
  "prs": [{"number": 42, "title": "...", "url": "...", "draft": true, "incomplete": false,
  "all_cleared": true, "blockers": [{"kind": "issue", "ref": "3177", "state": "cleared"}]}]}
```

## `keel cost-report [--root DIR] [--json]`

Report recorded or estimated token counts, estimated USD cost and per-model analytics from
the activity records under `.keel/activity`. It takes **no** project.yaml — the records are
the input.

```bash
keel cost-report --root . --json
```

A missing or empty activity directory is an empty report, not an error: a project that has
not stamped any activity has spent nothing keel can see. Always exits 0.

**The report says which figures are measured.** A record that carries a non-zero
`prompt_tokens` / `completion_tokens`, or a `delegate_usage` entry with non-zero counts, is
*measured*. A record that carries neither is priced at a placeholder of 1,500 prompt and 400
completion tokens and is *estimated*: for such a run the dollar figure is a run count times
a constant, not a bill (#1359). The text report states this on a `Token Basis` line directly
under the run count, above the first figure it qualifies:

```text
  Total Runs Tracked    : 2
  Token Basis           : ESTIMATED at 1,500 prompt / 400 completion tokens per run
                          No record carries measured token counts, so every figure below rests
                          on that placeholder. Read it as a run count, not a bill.
```

When some records carry counts and others do not, the line reads
`3 measured, 2 ESTIMATED at 1,500 prompt / 400 completion tokens per run`; when every record
carries them, `measured (all 5 runs carry token counts)`, or `measured (the 1 run carries
token counts)` for a single run. Whenever a run is measured, two more lines say what the
counts cover:

```text
                          Measured counts are the ones the records carry: keel records what a
                          hosted-API delegate reports, never an agent host's own tokens.
```

An empty report prints no basis line.

`--json` keeps every earlier key and adds:

| Key | Meaning |
| --- | --- |
| `token_basis` | `none` (no runs), `estimated` (no run measured), `mixed`, or `measured` (every run measured) |
| `measured_runs` | runs whose record carried a non-zero token count of its own or from a delegate |
| `estimated_runs` | runs priced at the placeholder; `measured_runs + estimated_runs == total_runs` |
| `assumed_tokens_per_run` | the placeholder itself: `{"prompt_tokens": 1500, "completion_tokens": 400}` |

**Where measured counts come from (#1373).** `keel delegate run --activity-run-id RUN` adds
the counts a hosted-API response reports to run `RUN`'s record, as one `delegate_usage` entry
per call, keyed by the call's id and priced at that call's model. The run keeps them through
every later phase stamp. The fields read are the ones each vendor documents:

| Vendor | Prompt | Completion |
| --- | --- | --- |
| `anthropic-api` | `usage.input_tokens` + `cache_creation_input_tokens` + `cache_read_input_tokens` | `usage.output_tokens` |
| `openai-api`, `openai-compatible` | `usage.prompt_tokens` | `usage.completion_tokens` |
| `google-api` | `usageMetadata.promptTokenCount` | `candidatesTokenCount` + `thoughtsTokenCount` |

An absent usage object, a missing field, a count that is not a non-negative integer, or a
zero on either side records nothing: no count is guessed. The `openai-compatible` shape is
confirmed for DeepSeek and OpenRouter. Another compatible server records counts only if it
returns that same `usage` object. Never recorded: an agent host's own tokens, a CLI or
profile delegate's, and Ollama's. A ship run whose delegates all ran as CLIs therefore stays
estimated, and a measured ship run is measured for its hosted-API delegate calls only.

## `keel init [--root DIR] [--force] [--wizard] [--auto]`

Scaffold a default `.keel/project.yaml` for the repo. keel detects the stack from marker
files (`Cargo.toml`→Rust, `go.mod`→Go, `pom.xml`→Java, `pubspec.yaml`→Flutter,
`pyproject.toml`/`setup.py`/`requirements.txt`→Python, `package.json`→Node,
`build.gradle*`→Android, else generic) and writes a config that already passes
`keel validate`. Refuses to overwrite an existing config unless `--force`.

A generic project gets `build_gate_cmd: "make test"` only when its Makefile has a `test`
rule. Otherwise keel has no command to name, so it writes none, and three texts say so,
each where it is read. `init` prints

```text
  build gate   : not configured — set knobs.build_gate_cmd in .keel/project.yaml to the command that runs your tests; until then the build gate blocks every run
```

(`keel setup` prints the same line under `validate`); the file carries a comment above
`knobs:` that says `build_gate_cmd is not set` and shows an example; and the `build` gate
[blocks every run](configuration.md#build_gate_cmd) with the finding `no build gate
configured: set knobs.build_gate_cmd …` until you set it (#1328).

`--force` replaces `.keel/project.yaml`; it does not delete or rewrite `.keel/extensions/*`.
Use it only when intentionally regenerating project config.

```bash
keel init                 # scaffold .keel/project.yaml for the detected stack
keel init --auto          # smart auto-detect stack, base branch, and test/lint gates without prompts
keel init --root ../app   # scaffold elsewhere
keel init --wizard        # prompt for base branch, merge window, commands, team
```

With `--auto`, keel inspects project marker files, detects the primary base branch from git
(`main`, `develop`, `master`, `trunk`), selects recommended test and lint commands, and prints a
structured summary report.

With `--wizard`, keel prompts for each value (base branch, the merge window, consent mode,
build/lint commands); press Enter to accept the default shown for each. The result always
passes `keel validate`.

<a id="init-wizard"></a>

### The merge-window question

`timezone` and `merge_window` are [all-or-nothing](configuration.md#timezone-and-merge_window)
— exactly one of them is a `ConfigError` — so the wizard asks for them as **one** decision
rather than as two independently skippable prompts:

```text
Configure a merge window (timezone + hours)? (y/n) [y]:
Timezone (IANA) [Europe/Istanbul]:
Merge window HH:MM-HH:MM [07:00-01:30]:
```

Answer `n` and neither key is written — a project with no window, which is a valid config.
Answer `y` and neither half is skippable: each answer is checked on entry with the very
checks `keel validate` will apply — `ZoneInfo` for the zone, and for the hours the
bundled schema's own `merge_window` pattern (two-digit hours `00`–`23`, minutes `00`–`59`),
`parse_window`, and the rule that the two ends must differ — and a value that will not
evaluate is reported in the validator's own words and asked for again, up to three times.
Give up on either half and the wizard drops the *pair* — it never writes one key without
the other.

The shape rule is read out of `project.schema.json` rather than restated, so the prompt
cannot accept what the schema refuses: `9:00-18:00` parses fine as a time but is not a
window keel writes, and the wizard asks again instead of scaffolding it. `09:00-09:00`
gets the same treatment for the opposite reason — the schema takes it and it is
[never open](configuration.md#timezone-and-merge_window), so the wizard asks again rather
than scaffolding a window that would defer every merge for ever.

<a id="init-team-step"></a>

### The team step

`--wizard` ends with a **team step** that writes [`knobs.team`](configuration.md#team) —
who implements, who gives the mandatory gate review, who reviews at each risk tier, and
how the jury gates. Its options come from the same probe
[`keel doctor --providers`](#keel-doctor) runs, so the block names providers that are
usable *on this machine* rather than seats copied out of somebody else's example. A
provider the probe did not find is never offered and cannot be typed in.

The first question is **quick-start vs customize**: quick-start takes every default and
asks nothing else (an implementer, a reviewer bench of one/two/three seats by tier
preferring two distinct vendors, no gate seat, no jury). Customize walks the rest —
implementer provider, its model and reasoning effort where the provider can express one,
the gate seat, the jury mode, the bench for each tier, and the review-comments mode.

Three rules the step will not let you break, because `keel validate` would not either:

- the gate seat is offered from every provider **except** the implementer, and is written
  with `distinct_from: implementer` — a gate review from the vendor that wrote the change
  is not a second opinion;
- reasoning effort is only asked for a provider that has a spelling for it, and only once
  a model is chosen for a vendor that spells effort as a model *suffix* (`agy`);
- the `jury` bench is offered only when the jury is set to **gating**. "The panel is the
  review" beside an advisory jury leaves that tier with nothing enforceable — no host
  reviewer slots, and an advisory verdict is not required evidence — which validation
  refuses outright.

On a machine where the probe finds nothing usable the step is skipped and no `team` block
is written at all — an absent block is not an empty one, and leaves `config_hash` exactly
where it was.

## `keel install-adapter <target> [--root DIR] [--force]`

Install the agentic **`/keel:<command>`** adapters (which ship with the keel package) into a
project, so they appear as slash commands (Claude) or skills (every other agent):

keel installs into the **two surfaces** that match how agents actually discover commands —
never one copy per agent (that would re-introduce file-copy drift):

| target | installs into | who reads it |
|---|---|---|
| `claude` | `.claude/commands/keel/<cmd>.md` | Claude Code, as native `/keel:<cmd>` |
| `skills` | `.agents/skills/keel-<cmd>/SKILL.md` | **non-Claude agents**, via their skill discovery / chat-command wrapper — **one shared copy** |
| `all` | both of the above | |
| `plugin` | `commands/<cmd>.md` (repo root) | the committed [agent plugin](plugin.md) — `/plugin install keel` exposes `/keel:<cmd>`. Installing it in each agent, with the update path: [install.md](install.md) |
| `site` | `website/params.js` (repo root) | the static site's `window.KEEL_ARGS` — each command's description, `argument-hint` and flag chips |

```bash
keel install-adapter claude          # → /keel:ship, /keel:regression, …
keel install-adapter skills          # → one shared keel-<cmd> skill set under .agents/skills/
keel install-adapter all             # both surfaces
keel install-adapter claude --force  # overwrite existing adapters
keel install-adapter plugin          # regenerate the committed plugin command files (commands/)
keel install-adapter site            # regenerate the site's argument surface (website/params.js)
```

The `plugin` target is **repo-level**, not per-project: it regenerates the committed
`commands/<cmd>.md` files the agent plugin ships (see [plugin.md](plugin.md)).
`make plugin` is the same command; a drift test fails if the committed files diverge from the
`src/keel/adapters/commands/` source bodies.

The `site` target is repo-level for the same reason: it renders `website/params.js` out of the
same frontmatter, and `make site-params` is the same command. Every published field is derived
— `desc` is the frontmatter `description`, `hint` is its `argument-hint`, and the flag chips
are that hint's top-level `[...]` groups — so the file has no hand-maintained region, and
`tests/test_install.py::TestSiteParamsGenerator` fails if the committed copy is not
byte-identical to the generator's output. Neither repo-level target is written by
`install-adapter all`, which installs the per-project surfaces only.

The `skills` surface is a **single** universal skill set (`keel-<cmd>`), not a dir per agent:
it is written once under `.agents/skills/` for any non-Claude agent that discovers skills
there, instead of one copy per agent. The skill body is the same project-neutral adapter,
wrapped with skill frontmatter.
Generated skill frontmatter intentionally contains only `name: keel-<cmd>` and `description`.
Claude-only command metadata such as `argument-hint` and `allowed-tools` remains on the
packaged command body / Claude command surface and is intentionally not copied into
`SKILL.md`, because current shared skills use the skill manifest shape rather than Claude
slash-command metadata.

The CLI (`keel ship`, `keel run-gates`, …) does the deterministic work; these adapters are
the **agentic** flows (per-round review, inline comments, delegation) the agent runs. The
shipped set: `ship`, `regression`, `implement`, `review-cycle`, `pr-loop`, `morning`,
`review-all-day`, `overnight`, `wrap`, `triage`, `stale-prs`, `ci-check`, `deps-audit`,
`flake-audit`, `coverage`, `work-block`, `swarm` (experimental). Existing files are skipped unless `--force` (so your
edits are never clobbered).

The generated surface is covered as a release contract: tests install into a clean temporary
project, verify that every packaged command has a matching Claude command and shared skill,
validate skill frontmatter, check idempotent skip / `--force` overwrite behavior, and scan the
generated files for consumer-specific strings. PyPI release smoke tests can reuse the same
`keel install-adapter all --root <tmp-project>` flow.

Generated adapter files carry a trailing `keel-generated` marker with the surface, command,
keel version, source hash, and generated-body hash. That marker powers the safe update flow:

```bash
pipx upgrade keel-workflow
# or: python -m pip install --upgrade keel-workflow

keel adapter-status all --root <repo>
keel update-adapter all --root <repo> --dry-run
keel update-adapter all --root <repo>
keel sync --root <repo> --dry-run
keel sync --root <repo>
```

The target is `all` or one of the surfaces `claude`, `skills`, `legacy-claude`.
`adapter-status` reports:

| status | meaning |
|---|---|
| `current` | installed generated file matches the packaged source |
| `outdated` | installed generated file is unchanged locally, but packaged source changed |
| `missing` | expected generated file is absent |
| `locally-modified` | generated file has a marker, but its body changed after install |
| `unknown` | file exists without a keel generated marker |

Legacy claude wrappers (`legacy-claude`, installed by `install-legacy-wrappers`) are
**opt-in**: any *absent* wrapper — whether never installed or installed and later
removed — is reported as *not installed* (omitted, not flagged `missing`), so a
project that never opted in shows no `legacy-claude` rows. Installed legacy wrappers
that are present are still freshness-checked like any other surface.

### Orphan & unmanaged surfaces

`adapter-status` also scans the managed surface directories (`commands/`,
`.claude/commands/keel/`, `.claude/commands/`, `.agents/skills/keel-*`,
`.agents/skills/source-command-*`) for files keel no longer manages and reports them in two
deliberately separated confidence classes. Both are **advisory and diagnostic only** — keel
never auto-deletes a file and these findings never gate a run.

| category | flag | meaning |
|---|---|---|
| `orphan` | always on | a file carrying a `keel-generated` marker whose `command=` is **not** in the installed keel command set — e.g. a `.agents/skills/keel-ship-v2/` left behind after the `ship-v2` command was removed. Fully decidable from the marker; reason code names the unknown command (`stale-marker: command 'ship-v2' not in installed keel`). |
| `unmanaged` | `--include-unmanaged` | a command-like file with **zero** keel markers (e.g. a stray repo-root `commands/*.md` body). Heuristic and opt-in only, because it cannot be cleanly distinguished from a legitimate project-only command. Commands the project declares as project-only (via `policy_pack.project_commands` / `policy_pack.command_routing` in `.keel/project.yaml`) are **never** flagged. |

```bash
keel adapter-status all --root <repo>                     # freshness + orphan (stale-marker)
keel adapter-status all --root <repo> --include-unmanaged  # also marker-less surfaces
keel adapter-status all --root <repo> --json               # machine-readable (adapters + orphans)
```

`keel sync` (and `update-adapter`) prints a one-line heads-up when any orphan/unmanaged files
are present — `N unmanaged keel-like file(s) found — run keel adapter-status for details` — so
the count surfaces during routine refreshes without changing what `sync` writes. Acting on the
findings is always a human decision; no `keel` command removes these files.

`sync` is the short everyday name for the same safe adapter refresh as
`update-adapter all`. It updates only `missing` and `outdated` generated adapter files. It
refuses to overwrite `locally-modified` or `unknown` files; those need a human merge.
`--dry-run` prints the same planned changes as `would-update` rows without writing. Adapter
updates never touch project-owned config, `.keel/extensions/*`, project-provided commands,
or local compatibility wrappers unless those files are explicitly marked as generated keel
adapter surfaces.

`sync` uses the keel package that is already installed in the active Python environment. It
does not contact PyPI, choose the latest version, or change the package installation. Upgrade
`keel-workflow` with `pipx`/`pip` first, then run `sync` from the consumer repository.

If a new keel release adds a command, `adapter-status` reports its generated files as
`missing` and `sync` creates them. If a packaged adapter step changes, unchanged generated
files become `outdated` and `sync` refreshes them. If a release changes the project config or
extension contract, that is not an adapter sync; it must be handled as a documented migration
and verified with `keel validate .keel/project.yaml --root .` plus
`keel plan .keel/project.yaml --root .`.

Extension schema migrations are separate from adapter command updates and must be documented
as their own versioned migration.

## `keel adapter-status [TARGET] [--root DIR] [--include-unmanaged] [--json]`

Report generated-adapter freshness plus orphan / unmanaged surface findings. `TARGET` is
`all` (default) or one of `claude`, `skills`, `legacy-claude`. The status vocabulary and
the orphan/unmanaged split are described under
[`keel install-adapter`](#keel-install-adapter-target---root-dir---force) above.

```bash
keel adapter-status all --root .
keel adapter-status all --root . --include-unmanaged --json
```

Advisory only: keel never deletes a file and no finding here gates a run. Exit 1 only on an
unknown target; otherwise 0, findings or not.

## `keel update-adapter [TARGET] [--root DIR] [--dry-run]`

Safely refresh generated adapters from the installed keel package. `TARGET` is `all`
(default), `claude` or `skills`.

```bash
keel update-adapter all --root . --dry-run
keel update-adapter all --root .
```

Updates `missing` and `outdated` files only, and refuses to overwrite `locally-modified` or
`unknown` ones — those need a human merge. Exit 1 only on an unknown target.

## `keel sync [--root DIR] [--target all|claude|skills] [--dry-run]`

The everyday short name for `update-adapter all`, plus the orphan heads-up and the
follow-up commands.

```bash
pipx upgrade keel-workflow
keel sync --root . --dry-run
keel sync --root .
```

`sync` uses the keel package already installed in the active environment: it does not
contact PyPI, choose a version, or change the installation — upgrade `keel-workflow` with
`pipx`/`pip` first. After a successful sync it prints the orphan count when there is one
and recommends `keel validate` / `keel plan`. Same exit codes as `update-adapter`.

## `keel install-legacy-wrappers <target> [--root DIR] [--command LEGACY=KEEL]`

Install thin compatibility shims for old command names after the parity matrix proves that
the corresponding `/keel:<command>` adapter is ready. This is the staged cutover tool for
projects that still expose legacy commands such as `/ship` or `source-command-ship`.

| target | installs into | generated wrapper |
|---|---|---|
| `claude` | `.claude/commands/<legacy>.md` | native legacy slash command that delegates to `/keel:<command>` |
| `skills` | `.agents/skills/source-command-<legacy>/SKILL.md` | shared non-Claude skill wrapper that delegates to `keel-<command>` |
| `all` | both of the above | |

```bash
keel install-legacy-wrappers all --command ship=ship
keel install-legacy-wrappers skills --command ship=ship --command morning=morning
keel install-legacy-wrappers all --force
```

By default, the command reads `docs/keel/parity-matrix.md`. Only rows whose status is
`parity-proven` or `deferred` may generate wrappers; missing or in-progress rows are blockers.
Use `--parity-matrix <path>` when running from another checkout or a downstream migration
tracking document. Existing files are skipped unless `--force`, so a project can keep its old
body until the replacement wrapper is reviewed.

The wrapper template intentionally contains no workflow copy. It preserves the user's original
issue/PR target and flags, including dry-run, jury/no-jury, review-comment mode, merge
behavior, and issue/PR targeting, then delegates to the installed keel adapter. The generated
files carry a `keel-generated` marker on the `legacy-*` surfaces so adapter updates and local
compatibility shims remain distinguishable.

## `keel swarm-plan <project.yaml> [--root DIR] [--issues N,N,…] [--issue N] [--issue-scope N=GLOB[,GLOB…]]... [--declared-file PATH] [--issue-title TITLE] [--issue-body BODY] [--issue-label LABEL] [--swarm-id ID] [--tree] [--delegate PROVIDER] [--review-delegate PROVIDER] [--effort low|medium|high] [--team PROFILE] [--reviewers 1|2|3] [--json]`

Perform deterministic static dependency analysis, scope prediction, conflict matrix calculation,
wave tier partitioning, **difficulty scoring and per-cluster staffing** across a list of backlog
issues without mutating git or spawning workers.

The issues are named by flag, not as positionals: `--issues` takes one comma-separated list and
`--issue` is repeatable. Each named issue is read once with `gh issue view N --json
title,body,labels`, run in `--root`, and planned from **its own** scope (#1274): a `Scope:` line
or `## Scope` bullet list in its body, else its `area:<name>` labels mapped through
`policy_pack.scan.areas`. An issue that declares no scope, or that cannot be read, is planned as
`*` — it conflicts with every other issue and gets a wave to itself, which past wave 1 is
`sequential_dependent` and refused by `swarm-land` until re-planned — and stderr names it. The
repeatable `--issue-scope N=GLOB[,GLOB…]` wins over what issue `N` says; `N` must also be named by
`--issues`/`--issue`, and at least one glob must follow the `=`. `--issue-title`,
`--issue-body`, `--issue-label` and `--declared-file` describe a single issue (or, with no issue
number, a synthetic issue `#1`) and are refused beside several. The syntax and the full order are in
[swarm.md](swarm.md#declaring-an-issues-scope).

```bash
keel swarm-plan .keel/project.yaml --issues 714,715,716,717 --tree
keel swarm-plan .keel/project.yaml --issue 714 --issue 715 --json
keel swarm-plan .keel/project.yaml --issues 714,715 --issue-scope 714=docs/keel/* --issue-scope 715=src/keel/swarm*.py --tree
keel swarm-plan .keel/project.yaml --issues 714,715 --team night-shift --effort high --json
```

Use `--tree` to print the plan as an ASCII tree in your terminal.

Every cluster in `--json` carries two extra records (#1017):

- **`difficulty`** — `band` (`easy`/`standard`/`hard`), `score`, the resolved risk `tier`,
  `file_count`, `dependency_depth`, and the `signals` that produced the score. It is a pure
  function of the risk tier from `knobs.tier3_globs`, the predicted file count, `priority:*`
  and `size:*` labels, and how much already-scheduled work the cluster depends on.
- **`assignment`** — the same record `keel ship --json` renders, resolved per cluster with
  *this* cluster's role, tier and difficulty band: `lead`, `implementer`, `effort`, `gate`,
  `reviewers[]`, `review_panel`, `fix`, and `warnings`. Seats come from
  [`knobs.team`](configuration.md#team) plus `knobs.team.by_difficulty`, with `--team
  <profile>` and the per-run flags above layered on top.

Scoring and staffing run **after** the partition and never feed back into it: changing
`team.by_difficulty` (or passing `--team`) changes who runs a cluster and cannot change which
wave it lands in.

## `keel swarm-status <project.yaml> [--root DIR] [--swarm-id ID] [--orphans] [--clean] [--json]`

Inspect each cluster's status (`running` / `passed` / `failed`) across
active or recent multi-agent swarm runs. Each row names the worker's **lead** and the difficulty
**band** it was staffed from, so the board answers *who is running this, and why that provider*.
The rows are grouped by **wave**, and each shows the live worker's **stage** (`consent` …
`pull_request`, then `done`; empty for a dry run's worker) and its **elapsed** time — to when it
ended, or to now while it runs — so a run in flight shows how far each worker has got
([#1280](https://github.com/berkayturanci/keel/issues/1280)):

```bash
keel swarm-status .keel/project.yaml --root .
keel swarm-status .keel/project.yaml --root . --swarm-id swarm-2026-08-15 --json
```

Without `--swarm-id` it reads the most recently written run under `.keel/state/swarm/`. The exit
code makes it usable as a gate ([#1280](https://github.com/berkayturanci/keel/issues/1280)):

| Exit | When | `--json` prints |
|---|---|---|
| `0` | the run was read | the run's state, plus `as_of`, each worker's `elapsed_s` and `waves` (below) |
| `0` | no `--swarm-id` was given and no run exists — nothing is in flight | `{}` |
| `1` | the run's state file exists but cannot be read — the wrong shape, or it cannot be opened (stderr names the file) | `{"swarm_id", "error_code": "unreadable-state", "error"}` |
| `1` | `--swarm-id` names a run that has no state file (stderr names it) | `{"swarm_id", "error_code": "unknown-swarm", "error"}` |
| `1` | the config does not load | nothing |

`{}` therefore always means "no run", never "a run keel could not read"; the text board is not
printed in either failure.

For a run it read, `--json` prints the state file's fields — `workers` stays the flat list it
always was, each record now with `wave`, `stage`, `started_at` and `finished_at` — and adds:

- `as_of` — the time the command read the run;
- `elapsed_s` on each worker — whole seconds to `finished_at`, else to `as_of`; `null` before it
  started;
- `waves` — the workers grouped by wave, lowest first:
  `[{"wave": 1, "clusters": ["cluster-1-714", …], "statuses": {"passed": 1, "running": 1}}, …]`.
  Wave `0` holds records written before workers carried their wave.

A state file written before these fields still loads.

**The review** ([#1440](https://github.com/berkayturanci/keel/issues/1440)). Each row also has a
**Review** column: what the last live `keel swarm-review` did with the cluster's pull request —
its status, how many seats approved and the head they reviewed (`posted 2/2 APPROVE @
596e3d8a`, `changes-requested 1/2 APPROVE, 1 REQUEST_CHANGES @ …`, `held 2/3 APPROVE, 1 failed @
…`, `already-merged`), or `not reviewed`. `--json` carries the whole record as each worker's
`review` (`null` when none) and the cell as `review_summary`. `swarm-status` reads no pull
request, so it shows the reviewed head rather than judging it stale; compare it with the pull
request's head. A state file without a review record reads as `not reviewed`. The record is a
report: `swarm-land` does not read it — `keel merge`'s evidence gate decides.

### Leftovers: `--orphans` and `--clean`

`--orphans` lists what swarm runs left behind instead of the board
([#1278](https://github.com/berkayturanci/keel/issues/1278)): every worktree registered at, and
every directory present at, `.keel/worktrees/<swarm_id>/<cluster_id>/`, every empty
`.keel/worktrees/<swarm_id>/`, and every local branch `swarm/<swarm_id>/<cluster_id>` — of every
run, or of the run `--swarm-id` names. Each is marked `remove` or `keep`, with the reason.
`--clean` lists them the same way and then removes the ones marked `remove`:

```bash
keel swarm-status .keel/project.yaml --root . --orphans
keel swarm-status .keel/project.yaml --root . --clean
keel swarm-status .keel/project.yaml --root . --swarm-id swarm-20260930-120000 --clean --json
```

| Leftover | `--clean` |
|---|---|
| a registration whose directory is gone | dropped by `git worktree prune` |
| a worktree of a finished run (a failed worker's, kept for inspection; one whose removal failed) | `git worktree remove --force`, then `rmtree` of anything left |
| a directory git does not know, or an empty run directory | removed |
| a branch whose worker recorded no push and no pull request | `git branch -D` |
| a branch whose worker pushed it, or that heads the pull request it opened | **kept** |
| a branch of a run with no state file | **kept**: nothing says whether it was pushed |
| anything of a run whose state has no `completed_at` (running, or killed) | **kept**, unless `--swarm-id` names that run |

keel cannot tell a killed run from a running one — both have a state file with no
`completed_at` — so naming the run with `--swarm-id` is your statement that no `swarm-run` of it
is still running. Nothing outside `.keel/worktrees/` and the `swarm/<id>/<cluster>` branch shape
is ever listed or touched: not a worktree elsewhere, not a directory that holds or sits inside a
registered worktree of another shape, not a branch such as `swarm/a/b/c`. Like
`keel worktree-remove`, it is a local cleanup and asks for no operator consent.

`--json` prints `{swarm_id, cleaned, leftovers, removed, failed}`, each leftover as
`{kind, swarm_id, cluster_id, target, action, reason}` and each failure with its `error`. It
exits `0` when the listing (and every removal) succeeded, and `1` when git cannot list the
worktrees or branches (`--json`: `{"error_code": "git-failed", "error"}`) or a removal failed.

## `keel swarm-run <project.yaml> [--root DIR] [--issues N,N,…] [--issue N] [--issue-scope N=GLOB[,GLOB…]]... [--declared-file PATH] [--issue-title TITLE] [--issue-body BODY] [--issue-label LABEL] [--swarm-id ID] [--max-workers N] [--worker-timeout SECONDS] [--live] [--approve-scope SCOPE] [--operator ID] [--consent-mode explicit|standing|agent] [--tree] [--delegate PROVIDER] [--review-delegate PROVIDER] [--effort low|medium|high] [--team PROFILE] [--reviewers 1|2|3] [--json]`

> **Experimental.** A live run implements each cluster and opens its pull request, but that pull
> request carries no review evidence; `swarm-land` merges it through `keel merge` once its review
> is recorded ([#1400](https://github.com/berkayturanci/keel/issues/1400),
> [#1287](https://github.com/berkayturanci/keel/issues/1287)). The swarm reviews only when you run
> `keel swarm-review` (below), which has run once, on a sandbox repository, with single-vendor
> review seats ([#1423](https://github.com/berkayturanci/keel/issues/1423#issuecomment-5946270010)). The live landing before it,
> on the same sandbox repository, had its reviews done outside the swarm ([#1281](https://github.com/berkayturanci/keel/issues/1281#issuecomment-5935366055)).

Without `--live` (a dry run) each cluster's worker is a `keel ship --dry-run --json` assessment,
run one at a time in this checkout; it dispatches no agent and commits nothing:

```bash
keel swarm-run .keel/project.yaml --root . --issues 714,715,716,717
```

With `--live`, each cluster's worker runs in its own git worktree under
`.keel/worktrees/<swarm_id>/<cluster_id>/`, up to `--max-workers` at a time (**default 4**, and
never more than the wave has clusters). Each of those workers is an agent CLI that **may call its
provider's API** for as long as it runs, then runs the gate suite in its worktree; keel has no
config key and no CPU, memory or API budget behind the flag
([#1280](https://github.com/berkayturanci/keel/issues/1280)), so size it to your provider quota
and machine:

```bash
keel swarm-run .keel/project.yaml --root . --issues 714,715 --live \
  --approve-scope filesystem,git,github --operator "$USER" --delegate codex --max-workers 2
```

A live worker is the cluster's **implementer seat**, dispatched by keel through the machinery
`keel delegate run` uses (`--role implement`, the worktree as its working directory), followed by
a commit on `swarm/<swarm_id>/<cluster_id>`, `keel run-gates --phases guard,test --defer-jury
--json` in the worktree, a push of that branch to `origin`, and one pull request per cluster
against `base_branch` whose body says `Refs #N`. keel then stamps the pull request with the
ship-provenance comment, applies the seat's attribution labels (`agent_label` and, when the seat
names a model, `model_label`, as `keel attribution` prints them; a label the repository lacks is
created first), and appends a `ship_run` record of the gates the worker ran for the pushed head
to the run ledger — the gates-pass `keel merge` requires — with `capture.not_run: true` and
`assessment.merge.action: defer`, so no reader counts it as a merged pull request (#1420). A
blocking gate the worker did not run (the deferred jury, a `pre-merge` gate) is recorded
`not_run`, and that record is not a pass. The seat is `assignment.implementer`: `--delegate`, else
a `--team` or difficulty bench, else `knobs.team.implement`. Every cluster's seat is planned before
any worker starts; a `subagent:` seat or a transport that cannot edit a worktree (`api`,
`ollama`, a generic profile) refuses the run with the cluster and the reason. A worker stops at
the first stage that fails and reports it as `stage` in its `cluster_results` entry (`consent`,
`worktree`, `implement`, `tamper`, `commit`, `gates`, `push`, `pull_request`); a failed implementer
or a red gate pushes nothing and opens nothing. A successful one reports `pr_url` and `stage:
done`, with `provenance_posted`, `labels_applied` and `gates_recorded` saying whether each of
those three landed; one that did not stops nothing and is a `warnings` entry naming the hold
it will cause at landing and how to clear it. The same stage is written to the worker's record in the run state as the worker enters
it, which is what `keel swarm-status` shows while the run is in flight. Each live cluster
result also says what became of its worktree — `worktree_state` (`removed`, `kept`,
`remove-failed`, `none`), `worktree` (its path while it is still on disk) and `branch_deleted`:
a worker that failed after its seat ran keeps its worktree for inspection
([#1278](https://github.com/berkayturanci/keel/issues/1278); `keel swarm-status --clean` removes
it later), and a removal that failed is a `warnings` entry of the run result.

`--live` needs the operator's consent for the scopes `filesystem`, `git` and `github`, obtained
as every live command obtains it: `--approve-scope` with `--operator`, or `KEEL_APPROVE_SCOPE` +
`KEEL_OPERATOR` under `consent_mode: standing`, or `automation.approved_scopes` +
`automation.operator`. Without it, or under `--consent-mode agent`, or without an operator,
`swarm-run --live` exits 1 before any issue is read. The parent delegates the consent to each
worker explicitly — exactly its own scopes, never wider — and records who, which scopes, which
clusters and when as `consent` in the run's state file and in `--json`; the workers' children run
without the `KEEL_*` consent variables. It also appends the delegation to the run ledger as a
`consent_delegation` record before any worker starts — a run whose delegation cannot be written
is refused — and one more per cluster pull request a worker opens, which `keel consent-verify`
reads (#1400). See [Consent delegation](swarm.md#consent-delegation).

A dry run's worker runs the standard `keel ship` backbone machine, launched
with its cluster's resolved team: the implementer seat becomes `--delegate`, each staffed
reviewer slot a `--review-delegate`, the cluster's role `--role`, and the bench it was staffed
from `--effort` / `--team`. Passing the last two means **the child inherits the cluster's
difficulty bench** and re-resolves to the same seats rather than deriving a different team from
config alone; a `--delegate` on the same line still wins, so the parent can override what the
bench chose. A seat that is a host `subagent:` rather than a provider is left to the adapter,
which is the layer that can spawn one. A role label outside `[A-Za-z0-9][A-Za-z0-9._-]*` is
dropped rather than passed — it would be read as a flag by the child — and the reason is
recorded in `assignment.warnings`.

Each worker's gate run — a dry run's child `keel ship`, which runs the project's gate suite too,
or a live worker's `keel run-gates` — is bounded by `--worker-timeout SECONDS` (a positive
integer); a live worker's implementer runs under its own delegate timeout (1800 s). Left out, the budget is
`knobs.gate_timeout_s + knobs.jury_timeout_s` — `1200` with neither knob set — rather than
the fixed 300 s that killed a suite the project itself allows ten minutes
([#1279](https://github.com/berkayturanci/keel/issues/1279)). A worker killed by it fails its
cluster with `code: 124` and `timed_out: true` in its `cluster_results` entry, and its output
ends with a line saying it timed out, so the reason is not read as a failing test. Raise it
when the suite's gates add up to more than one gate plus one jury:

```bash
keel swarm-run .keel/project.yaml --root . --issues 714,715 --worker-timeout 3600
```

Issues are named by `--issues` / `--issue`, and each one's scope is read and overridden
(`--issue-scope`) exactly as for `swarm-plan`. Rebalancing across waves is
decided by the plan, not by a flag: when a cluster's issue fails, `rebalance_swarm_plan` drops the
clusters carrying that issue from the remaining waves (there is no runtime file-divergence audit).

**The plan is persisted ([#1275](https://github.com/berkayturanci/keel/issues/1275)).** Before
any worker starts, `swarm-run` writes the plan it executes to
`.keel/state/swarm/<swarm_id>.plan.json`, beside the run's state file — its
`SwarmPlan.to_dict()` under `{"schema": "keel.swarm-plan", "version": 1, "plan": …}` — and names
the file on stderr and as `plan_file` in `--json`. It is the plan as planned, before any
rebalance; `swarm-land` lands from it (below). A live run refused before its workers start writes
none.

## `keel swarm-review <project.yaml> [--root DIR] [--wave N] [--swarm-id ID] [--review-delegate PROVIDER] [--reviewers 1|2|3] [--max-workers N] [--seat-timeout SECONDS] [--live] [--approve-scope SCOPE] [--operator ID] [--consent-mode explicit|standing|agent] [--json]`

> **Experimental.** It has run once, on a sandbox repository, with two review seats of a single
> vendor ([#1423](https://github.com/berkayturanci/keel/issues/1423#issuecomment-5946270010)): one run on a toy repository is
> not a track record. Opt-in: neither `swarm-run` nor `swarm-land` calls it.

Review each cluster pull request of one wave with the cluster's own reviewer seats, and post their
verdicts through `keel review`, pinned to the head they reviewed — the step between
`swarm-run --live` and `swarm-land --live` that no longer needs a host agent:

```bash
keel swarm-review .keel/project.yaml --root . --swarm-id swarm-714 --wave 1
keel swarm-review .keel/project.yaml --root . --swarm-id swarm-714 --wave 1 --live \
  --approve-scope filesystem,git,github --operator "$USER"
```

It reviews the plan `swarm-run` persisted (`.keel/state/swarm/<swarm_id>.plan.json`; the newest
run without `--swarm-id`); with none, it exits 1. For each cluster of `--wave`:

1. **The pull request** is found as `swarm-land` finds it — the number the worker recorded,
   confirmed open, else the one open pull request for `swarm/<swarm_id>/<cluster_id>`. A cluster
   with none is `skipped`, one whose pull request merged is `already-merged`.
2. **What it must meet.** keel reads the pull request's head and resolves the tier and review
   contract `keel review` resolves from its diff: the verdict count `keel review` refuses to
   under-post, and `require_distinct_vendors`.
3. **Who reviews.** The cluster's reviewer seats — those `swarm-plan` prints as `review X, Y`,
   or re-resolved through the same resolver with `--review-delegate` (positional per slot) and
   `--reviewers`, the implementer that ran kept. Each seat is planned as
   `keel delegate run --provider <seat> --role review` plans it. Refused: a `subagent:` seat
   (only an agent host spawns one), a seat nothing makes read-only (a `delegate_profiles` entry
   without `review_args`), and a seat from the implementer's own vendor. The built-in CLIs run
   with their documented read-only invocation and read the code in their checkout; an `api` or
   `ollama` seat has no tools, so it reviews the diff and issue text its brief carries. The
   cluster is `refused`, before anything runs, when the eligible seats are fewer than the count,
   when `require_distinct_vendors` is on and two share a vendor, or when the tier's review is the
   jury panel (run it and use `keel review --from-jury`).
4. **A dry run stops here** (`planned`): it reads, and checks out, runs and posts nothing.
5. **Live**, each eligible seat runs — up to `--max-workers` at once, each bounded by
   `--seat-timeout` — in its own detached worktree at the head,
   `.keel/worktrees/<swarm_id>/<cluster_id>.review-<slot>`, removed when the seat ends whichever
   way (a crash's leftover is one `keel swarm-status --clean` removes). It runs with no forge
   token, no `gh` login, no git credential helper and no network transport for git, as a live
   implementer does, and a change to the repository's git config or hooks while it ran holds the
   cluster. Its brief is `/keel:ship` s7's: its focus slice, the refute-not-approve stance, no
   cross-reading, the head pinned, the issue text and the diff keel read with `gh pr diff`, and
   the one JSON verdict it must end with (`verdict` `APPROVE` or `REQUEST_CHANGES`, `scope`,
   `findings`, `testing`). keel reads it through `keel review --reviews`' own parser and the
   evidence gate's substance rule, after the verdict word is read the gate's own way
   (`evidence.review_verdict_token`). A seat that expressed a rejection is never discarded:
   any word outside `APPROVING_VERDICTS`, or an approval carrying a critical or major finding,
   is posted as `REQUEST_CHANGES` — an empty scope gets a keel-written sentence naming the seat
   and head, and a malformed finding is carried as one `major` finding quoting it. Only an
   approval must pass the parser and the substance rule; one that does not, and an answer with
   no readable verdict (no JSON object, no verdict word, a failed run), is a **failed** seat.
6. **Posting.** keel re-reads the head, then posts with `keel review --live`, which refuses if
   the head moved in between. With every seat readable, all verdicts are posted, approvals and
   change requests with their findings: the evidence gate reads each reviewer's latest verdict
   at the head (#1426), so one change request holds `keel merge` with
   `review-verdict-not-approved` and the cluster is `posted-changes-requested`. **Fail closed on
   a failed seat:** with no rejection nothing is posted (`held`, *seat X did not return a
   readable verdict; rerun swarm-review*); with a rejection, only the rejection(s) are posted —
   below the tier's count if need be, which `keel review` accepts for a verdict that does not
   approve. Nothing is posted either when the head moved, when a seat changed the git setup,
   or when every seat approved but fewer than the count. Each verdict names its reviewer (`swarm-review-<slot>-<vendor>`),
   vendor and model from the seat's attribution, under the run id `<swarm_id>/<cluster_id>`, so
   a second run on the same head edits the same comments.

`--live` needs the scopes `filesystem`, `git` and `github`, approved as for `swarm-run`; `agent`
consent mode and missing scopes exit 1 before the plan is read. The consent flags are passed to
each `keel review`. `--json` prints `{swarm_id, wave_index, dry_run, status, clusters,
warnings}`, each cluster with its `status`, `reason`, `pull_request`, `head_sha`, `tier`,
`required`, `seats` and `verdicts`. A live run also records each cluster's outcome in its worker
record of the run state as `review` (#1440) — status, reviewed head, each seat's slot, vendor and
outcome, `reviewed_at` and the run id — replacing any earlier record, which `keel swarm-status`
shows; a dry run records nothing. Exit `0` only when every cluster is `posted` (live, every
seat approved), `planned` (dry run) or `already-merged`; `posted-changes-requested` exits 1.

## `keel swarm-land <project.yaml> [--root DIR] [--wave N] [--issues N,N,…] [--issue N] [--issue-scope N=GLOB[,GLOB…]]... [--declared-file PATH] [--issue-title TITLE] [--issue-body BODY] [--issue-label LABEL] [--swarm-id ID] [--live] [--transport auto|graphql|rest] [--approve-scope SCOPE] [--operator ID] [--consent-mode explicit|standing|agent] [--delegate PROVIDER] [--review-delegate PROVIDER] [--effort low|medium|high] [--team PROFILE] [--reviewers 1|2|3] [--json]`

Land a wave by merging each cluster's pull request through `keel merge` — the same code, one
cluster at a time ([#1287](https://github.com/berkayturanci/keel/issues/1287)):

```bash
keel swarm-land .keel/project.yaml --root . --swarm-id swarm-714 --wave 1 \
  --approve-scope filesystem,git,github --operator "$USER"
keel swarm-land .keel/project.yaml --root . --swarm-id swarm-714 --wave 1 --live \
  --approve-scope filesystem,git,github --operator "$USER"
```

**Prerequisites.** A cluster lands only where `keel merge` would merge its pull request: CI must
run on it, and the PR needs its review verdicts. The live worker arms keel merge's evidence gate
when it opens the PR, with the ship-provenance comment a live `keel ship` run posts, applies the
seat's attribution labels and records the gates-pass for the head it pushed (#1420). Without CI
or the verdicts every cluster is held with `keel merge`'s reason (for example *CI did not run on
a non-docs PR (empty check set)* or *missing evidence: …*) and the command exits 1 — see
[swarm.md](swarm.md#5-landing-keel-swarm-land).

**Which plan lands ([#1275](https://github.com/berkayturanci/keel/issues/1275)).** The run is
`--swarm-id`, else the most recently written state file under `.keel/state/swarm/` (a
`<id>.plan.json` never counts as a run). When `swarm-run` persisted a plan for that run,
`swarm-land` lands **exactly that plan's wave** — the one whose branches exist — and stderr names
the file; `--issues` is then optional. Named issues are still read and re-planned, but only to
compare: if they now plan differently (an issue re-scoped, relabelled, added or dropped), stderr
prints a warning listing each difference and the persisted plan is landed anyway, never a silent
switch. Only when no plan was persisted is the wave re-planned from the issues, read and scoped
as for `swarm-plan` — pass the `--issue-scope` flags the run was planned with, or the wave
numbers will not line up — and stderr says it re-planned. A persisted plan keel cannot use —
unreadable, not JSON, malformed, another run's, or a schema version this keel does not read — is
refused: exit 1, the file and the reason on stderr, nothing read, nothing landed. `--json` adds
`plan_source` (`"persisted"` or `"re-planned"`) and `plan_drift` (the warning's lines; `[]` when
nothing differs or nothing was compared) to the landing result.

The landing mode is **derived, not chosen**: `evaluate_wave_landing_mode` reads the plan's mode for
the wave — wave 1, and a later wave none of whose clusters depends on an earlier wave's issue, land
as a direct batch; a `sequential_dependent` wave is refused (#1276) — so there is no `--mode` flag
to get wrong. `--wave` selects the wave (default `1`); without `--live` the command reports what it
would land, or what it would refuse. An issue that declares no scope is planned as `*` and
conflicts with every other issue, so any wave after the first that holds one depends on the
waves before it and is refused: land wave 1, re-plan the rest, and land again.

**Each cluster lands through `keel merge`.** For every cluster of the wave, in plan order:

1. **Its pull request** is the number the live worker recorded in the run state, confirmed with
   `gh pr view` to be open, headed by `swarm/<swarm_id>/<cluster_id>` and aimed at `base_branch`;
   with no record, the one open pull request `gh pr list --head swarm/<swarm_id>/<cluster_id>`
   names. None, several, a merged or closed one, or one for another branch or base holds the
   cluster with that reason.
2. **`keel merge` runs it** — its own parser, its own function: the merge window, the merge lock
   (claimed for this one merge and released), operator consent, the merge state (`DIRTY`,
   `BLOCKED`, … refuse), the CI rollup, the review-evidence gate, the gates-pass for the head, the
   checkpoint gate, the squash pinned to the verified head, and the drift check after it.
   `--transport`, `--approve-scope`, `--operator` and `--consent-mode` are passed through; every
   other `keel merge` setting is its default.
3. **The outcome**: merged → `landed`; refused → `held` with `keel merge`'s reason
   (`PR #12: keel merge: merge window is closed`); the merge call failed → `failed`; drift after
   the merge → `landed` with a `warning`. The run state records each cluster's `merged` / `held` /
   `failed` at `s10` with its pull request.
4. **A landed cluster is closed** ([#1422](https://github.com/berkayturanci/keel/issues/1422)) as
   `/keel:ship` closes an issue at s11–s12: the `ship_run` record whose gates-pass `keel merge`
   accepted for the merged head is appended again as the landing's (`command: swarm-land`,
   merge action `merge`, the merged head, the reviewers whose verdicts counted, this run's
   consent), the `keel.closure-comment.v1` comment rendered from it is posted through
   `keel post-comment`'s code to the pull request and each of the cluster's issues (run id
   `<swarm_id>/<cluster_id>:closure`), and each issue is closed as completed. It needs the
   consent the merge needs — `github` covers the comments and the close. Anything that fails is
   a `warning`; the merge stands and the next cluster lands. Re-running posts nothing twice: the
   landing record is reused, the closure comment edited in place, a closed issue left alone. A
   held or failed cluster, and a dry run, post and close nothing. `keel evidence-verify --phase
   all --pr <n> --issue <issue>` then passes both closure items (the pull request says `Refs
   #N`, so name the issue).

One cluster's outcome never stops the next, and the command exits `0` only when every cluster
landed. `--json` adds `pull_requests` (cluster → number) and `closures` (cluster →
`closure_posted`, `closed_issues`, `already_closed`, `warnings`; `dry_run: true` in a preview).
Without `--live` each cluster goes through `keel merge --dry-run`: every check, no merge, no
state written, nothing posted or closed — and, like `keel merge --dry-run`, it needs the
operator's consent.

- **A dependent wave is refused (#1276)**: a `sequential_dependent` wave — in a freshly built plan,
  every wave after the first — had its branches cut before the earlier wave it depends on landed.
  `swarm-land` refuses it, dry run or live: no pull request looked up, no `keel merge`, `mode` is
  `refused`, `refused` names the issues it depends on, and the exit code is 1. Land the earlier
  wave, then re-plan the remaining issues (`keel swarm-plan` / `swarm-run` without the landed ones)
  and land again.
- **Your checkout (#1279)**: landing checks out, rebases and merges nothing in the `--root`
  checkout — the base advances on GitHub — so a dirty working tree no longer matters. HEAD is read
  before the wave and returned to if anything moved it; a return that fails is reported in
  `warnings`.
- **Review evidence (#828)** is `keel merge`'s gate: armed gate label, tier-derived verdict count,
  verdicts pinned to the pull request's head. A cluster whose pull request does not verify is
  **held** with the missing items, in a dry run too. `knobs.swarm_review_evidence: false` no longer
  skips it — `keel merge`'s gate has no opt-out — and `swarm-land` says so on stderr.

## `keel-visual swarm <project.yaml> [--root DIR] [--swarm-id ID] [--out FILE] [--serve] [--port PORT] [--json]`

Render an interactive 2D DAG cluster-partition graph and a pseudo-3D multi-wave topology, as a
rendered snapshot (re-run to refresh):

```bash
keel-visual swarm .keel/project.yaml --root . --out keel-swarm.html
keel-visual swarm .keel/project.yaml --root . --serve --port 8766
```

The DAG is the plan `swarm-run` persisted as `.keel/state/swarm/<swarm_id>.plan.json`; with
none, or one it cannot read, the page says so instead of drawing one. `--json` prints the
payload: `swarm_id`, `plan` (or `null`), `plan_status` (`persisted`/`missing`/`unreadable`),
`plan_detail` and `state`. See [swarm.md §6](swarm.md#6-visual-dashboard-integration-keel-visual-swarm).

## Exit codes

Most commands use only 0 and 1; a few give a third answer its own code, so a caller can tell
"not yet" from "no".

| code | meaning |
|---|---|
| 0 | success (`keel stale-blockers`: every blocker on the scanned PRs was read; check `truncated` for whether `--limit` capped the PR list) |
| 1 | a config was invalid/missing, a plan target could not be loaded, or the command's own check failed or blocked |
| 2 | no command given (help printed); a usage error argparse rejects (an unknown flag, a bad choice); `keel evidence-verify`: required evidence is still `waiting`; `keel verify-merge`: the result is `unknown` or `incomplete`; `keel run-gates`: `--phases` names an unknown phase; `keel ship`: a `--loop-iteration` contradicts the loop policy; `keel stale-blockers`: some blocker's state could not be read |
| 3 | `keel merge`: the merge landed, but drift was detected — it may have written over work another PR merged after this one branched |
