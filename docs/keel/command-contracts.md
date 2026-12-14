# Command contracts

Keel command contracts are stable JSON records for agent adapters and parity tests. They
describe what a command would do before an adapter starts mutating work.

## Where contracts appear

- `keel plan <project.yaml> --json`
- `keel plan <project.yaml> --command <adapter> --json`
- `keel plan <project.yaml> --command <adapter> --live --json`
- `keel ship <project.yaml> --dry-run --json`
- `keel ship <project.yaml> --live --json`
- `keel ship <project.yaml> --compound --dry-run --json`
- `keel ship <project.yaml> --compound --live --json`
- `keel work-block <project.yaml> --json`
- `keel work-block <project.yaml> --live --json`
- `keel ledger <project.yaml> --json`
- `keel status <project.yaml> --json`
- `keel checkpoint <project.yaml> --json`
- `keel resume <project.yaml> --json`
- `keel implement <project.yaml> <issue> --dry-run --json`
- `keel implement <project.yaml> <issue> --live --json`
- `keel ci-check <project.yaml> --pr <number> --json`
- `keel morning <project.yaml> --json`
- `keel morning <project.yaml> --live --json`
- `keel wrap <project.yaml> --json`
- `keel overnight <project.yaml> --json`
- `keel regression <project.yaml> --json`
- `keel regression <project.yaml> --live --json`
- `keel review-all-day <project.yaml> [days] --json`
- `keel review-all-day <project.yaml> [days] --live --json`

Human-readable output remains the default. JSON output is the adapter-facing contract.

## Contract envelope

Every contract includes:

| field | meaning |
|---|---|
| `schema_version` | Contract schema identifier. Current value: `keel.command-contract.v1`. |
| `command` | Adapter command being planned. |
| `mode` / `dry_run` / `no_mutations` | Whether this record represents a non-mutating rehearsal. |
| `project` | Resolved project config summary plus stable `config_hash`. |
| `workflow_profile` | Command profile metadata. `ship` is `standard` by default; `keel ship --compound` (`--profile compound`) selects a first-class `compound` profile that inherits the shared ship primitives and declares step overrides. |
| `implement_mode` | The resolved s4 profile (`mode`: `default` \| `tdd`, its `source`, `phases`, `gate`) and, beside it, the s4 iteration loop as `loop` — `{enabled, max_iterations, gate_output_max_bytes, source, wraps}`, resolved from `knobs.loop`, `--loop` and `--max-iterations` (`wraps` is `implementation` under `tdd`, else `implement`). A project with neither knob publishes `mode: default` and `loop.enabled: false`; the ledger's `run_context.implement_loop` then records `max_iterations: null`, because a policy that is off bounded nothing. |
| `graph` | Command step graph. `ship` (both profiles) uses the fixed backbone steps; other adapters expose their command-local steps; project commands expose a single `project_command` graph entry. |
| `backbone_plan` | Fixed keel backbone with gates, add-only extension slots, and loaded hooks slotted onto steps. |
| `gates` | Planned gate specs, including kind, phase, failure behavior, source, and capability declarations. |
| `project_commands` | Project-provided commands declared by policy, separate from packaged keel adapters. |
| `extension_hooks` | Loaded extension hooks grouped by slot. |
| `extension_problems` | Fail-soft extension load problems. |
| `required_capabilities` / `optional_capabilities` | Capability names the adapter should evaluate before mutating work. |
| `capabilities` | Runtime evaluation for the current environment. |
| `github_transport` | Selected GitHub transport and degraded GitHub operation capabilities. |
| `run_ledger` | Structured JSONL run-ledger storage and schema contract. |
| `checkpoint` | Resumable checkpoint storage and resume/reconcile contract for ship and work-block runs. |
| `capture` | Post-merge capture marker, skip vocabulary, fail-soft, recursion-guard, redaction, and verifier contract. |
| `agent_output_provenance` | Deterministic untrusted-output tagging contract for agent findings, review/jury verdict material, step handoffs, and feedback workflows. |
| `resource_claims` | Single-host `mkdir` resource-claim primitive; denial is structured feedback, and `keel merge` is the core merge-lock consumer. |
| `closure_comment` | Present for `ship` (both profiles); the deterministic, consumer-neutral closure-comment contract describing how the s11 ship-outcome comment is rendered from the `ship_run` ledger record. |
| `evidence` | Present for `ship` (both profiles); the pre-merge evidence contract used by `keel evidence-verify`. The gate is armed by deterministic ship provenance (a trusted `keel.ship-provenance.v1` comment — the primary signal, checked ahead of the branch name — ship-style branch, review marker, trusted `keel ship` assessment comment, ship-run ledger record, or the legacy `evidence_gate_label`), and only an operator waiver label disarms it. Assessment comments arm the gate but are not accepted as evidence. The contract carries an `enforced` flag and, when not enforced for a hand-authored PR, an empty `required` set. When enforced it is fail-closed. |
| `step_verification` | Present for `ship` (both profiles); the fail-closed step completion contract that maps required public evidence onto backbone steps and defines the structured handoff object every successful step must produce. |
| `assignment` | The reviewer bench is a pure function of config + tier + role + `--reviewers` + `--review-delegate`; the jury flags never move it, and one that is ignored on a jury-panel tier is reported in `warnings`. Present for ship-like commands (`ship`, `pr-loop`, `review-cycle`, `work-block`, `overnight`); the resolved `knobs.team` team for this run — `implementer`, `gate`, `reviewers[]` (per-slot `provider`/`model`/`effort`), `review_panel`, `jury`, `fix`, and `warnings`. Resolved once and shared with `review_merge_contract.reviewers.slots`, so the bench a host dispatches and the contract it publishes cannot disagree. `keel ship` re-resolves it against the tier classified from the real diff. Since #1017 the block also always carries five more keys, present on every resolution rather than only when staffing is configured: `lead` (the seat coordinating a batch; the host agent when `knobs.team.lead` is unset), `effort` (the implementer seat's effective reasoning effort), `difficulty` (the band this was resolved for, `null` outside a swarm plan), `team_profile` (the `--team` name, `null` when none), and `bench` (config paths of the `knobs.team` benches that applied, `[]` when none). A reader can therefore always ask "who led this, at what effort, from which bench" without testing for the keys' existence. |
| `run_controls` | Present for agentic/looping commands (`ship`, `pr-loop`, `review-cycle`, `work-block`, `overnight`); deterministic run budgets, per-slot step caps, and oscillation hard-halt rules. |
| `artifact_renderers` | Present for `ship` (both profiles); canonical renderer contract for PR bodies, issue updates, review verdicts, jury verdicts, and extension result output. |
| `side_effects` | Declared possible live-run side effects and whether dry-run mutates. |
| `operator_consent` | Operator consent requirement, approved mutation scopes, delegated-agent scope, and consent record metadata. |
| `issue_intake` | Present for work-owning flows (`ship`, `implement`, `overnight`); extracted objective, deliverable, acceptance criteria, readiness, questions, and ledger metadata. |
| `morning_contract` | Present for `morning`; project-neutral daily-brief sections, health providers, report destinations, priority sources, and deferral queue metadata. |
| `session_contract` | Present for `wrap`, `work-block`, and `overnight`; project-neutral linked-worktree, gate, PR, merge-window, report, deferral, work-block, and ship-handoff metadata. |
| `scan_contract` | Present for `regression` and `review-all-day`; project-neutral scan target, scope, dedupe, issue-write, reviewer-isolation, and final-report metadata. |
| `reporting_contract` | Present for `coverage`, `deps-audit`, and `flake-audit`; project-neutral codename anchors, idempotency/dedupe rules, dry-run write behavior, degradation modes, and ship handoff metadata. |

Project command entries include name, local command path, description, agent role, path
selectors, required/optional capabilities, side effects, dry-run safety, and source
(`policy_pack.project_commands` or `policy_pack.command_routing`). The contract never embeds
the project command body.

`backbone_plan[].extension_slots` exposes every customization slot for every fixed backbone
step, even when no project extension is loaded there. Each slot entry includes `name`,
`step_id`, `execution_mode`, `may_block`, `adapter_required`, `hook_count`,
`customization: add-only`, and `failure_mode` (`fail-soft` or `blocking-capable`). This is
the machine-readable guarantee that project customization can add checks, reports, gates, or
capture behavior without removing, replacing, reordering, or weakening core steps.

## Operator consent block

Every command contract includes `operator_consent`:

| field | meaning |
|---|---|
| `schema_version` | Consent contract schema identifier. Current value: `keel.operator-consent.v1`. |
| `requires_operator_consent` | `true` only when this run is live and approved scope is missing. |
| `would_require_operator_consent` | Whether the command has live-run mutation classes, including under dry-run. |
| `status` | `not-required-dry-run`, `not-required-read-only`, `missing`, `approved`, or `agent-delegated`. |
| `mode` | Resolved consent mode: `explicit`, `standing`, or `agent`. Mode precedence is CLI flag, `KEEL_CONSENT_MODE`, project config, built-in `explicit`. |
| `consent_scope` | Mutation classes required for a live run: `filesystem`, `git`, `github`, `secrets`, `release`, `production-adjacent`. |
| `approved_scope` / `effective_approved_scope` / `missing_scope` | Scope approved by the operator or standing approval, the subset that matches the resolved plan, and any live-run gap. |
| `approval_source` | `none`, `flag`, `env`, or `config`, showing where approval came from. In `standing` mode, precedence is flag, then `KEEL_APPROVE_SCOPE`, then `automation.approved_scopes`. |
| `consent_prompt` | Consumer-neutral prompt generated from the resolved command, target, mode, and scopes. |
| `risk_trust_escalation` | Two-signal escalation decision from risk tier and trust signal plus repeated-retry, conflicting-source, large-diff, and side-effecting-action triggers. |
| `delegated_agent_scope` | Scope adapters must pass to delegated agents; scope expansion must block or escalate. |
| `consent_record` | Local metadata for approved live runs: timestamp, operator, workflow, target, scopes, approval `source`, and `secret_values_recorded: false`. |

Dry-run contracts do not require approval, but still expose the live scopes that would need
approval. Live contracts with missing consent are preflight blockers and must stop before
files, git state, GitHub state, releases, secrets, or production-adjacent systems are touched;
when invoked with `--json`, `ship` and standalone commands also include a top-level `error`
string naming the missing scopes and `--approve-scope` flag.
In `agent` mode, keel emits `status: agent-delegated`; adapters must rely on the host
agent permission model for the actual approval prompt while still respecting the emitted
scope and every non-consent gate.

`risk_trust_escalation` uses schema `keel.risk-trust-escalation.v1`. It is deterministic,
consumer-neutral, and enforced at the execution layer. Side-effecting or irreversible work
always gates; repeated retry, conflicting sources, and large diffs gate; low-risk work can
be sampled by a deterministic bucket; and the risk/trust matrix is based on risk tier plus
trust signal, not model confidence alone. Unknown risk or trust values fail closed.

## Consent-boundary reconciliation (audit GAP-12)

The `operator_consent` block gates the command *contract* an agent renders before a live
run — it does not gate the side effects themselves. Every real mutation (git push, `gh pr
create`/`comment`/`merge`, label writes) is executed by the agent directly and never passes
a consent check, and the consent `status`/`scopes` recorded on the ledger are whatever the
agent passed. `keel consent-verify <project.yaml> --pr <N>` is the deterministic post-hoc
reconcile that closes this gap: it checks the side effects actually **observed** on a PR
against the scopes that were **approved** in the ledger's consent record.

The reconcile is pure (`keel.consentverify.reconcile`). Each observed effect maps to its
required consent scopes through `keel.consent.side_effect_scopes` — the same canonical scope
vocabulary as `operator_consent`, not a parallel one:

| observed effect | required scopes |
|---|---|
| `pr_exists` (the PR exists → branch push + `gh pr create`) | `git`, `github` |
| `comment` (a comment was posted) | `github` |
| `merged` (the PR was merged) | `github` |
| `label` (labels were written) | `github` |

Any observed mutation whose required scope is not in the ledger's approved scopes is flagged
as `mutation <kind> not covered by approved consent scopes`. The verdict is fail-closed only
on a real breach:

- **advisory** (exit 0) — no consent record exists for the PR (`run_context.consent.status`
  is blank): a pre-consent or agent-self-reported PR, nothing to reconcile against, so
  back-compat is preserved;
- **pass** (exit 0) — a consent record exists and every observed mutation is covered;
- **fail** (exit non-zero) — a consent record exists but an observed mutation exceeds it.

The approved scopes come from `run_context.consent.scopes` on the latest ship-run record.
The CLI observes PR state, comments, merged, and labels through `gh` (fail-soft); offline
fixtures (`--offline` with the observed-effect flags, `--ledger-jsonl`) drive the same pure
path. A live `gh`/`git` proxy that gates side effects as they happen is a separate,
heavier follow-up and is out of scope.

## Core-owned merge execution

`keel merge` and `keel verify-merge` take `--transport auto|graphql|rest` and record which
wire answered (`transport: gh-graphql | gh-rest`). A host whose proxy blocks GitHub's
GraphQL endpoint can still run the sanctioned path: the reads and the merge go over REST,
and every other term of the contract is unchanged.

Ship-style adapters must route s10 through `keel merge`; raw `gh pr merge` calls bypass
deterministic enforcement and are a spec violation. The command performs the live merge in
one fail-closed path:

1. acquire the single-host `merge` resource claim;
2. re-run the configured merge-window check inside the claim;
3. read the live PR check rollup and classify failure before pending. An **empty** rollup
   is its own `no-checks` state, not a pass — no check has reported for this head. It is
   allowed through only when every changed path is a docs path (the carve-out for PRs no
   workflow is expected to trigger); on any other PR it blocks;
4. run `evidence-verify` for the current PR artifacts;
5. require a SHA-stamped gates-pass: the **latest** `ship_run` ledger record for the PR
   whose `git.head_sha` equals the PR's current head — or a head it covers, one it descends
   from by `keel capture-land` commits alone (#1203) — must have passed its gates — so
   neither a stale green run from an older head nor a green run superseded by a later red
   one on the *same* head can authorize the merge. A gate flagged `not_run` (the
   command-only runner does not dispatch agentic gates) never counts as passed when the
   project declared it `on_fail: block`;
6. require a **covering checkpoint** for the run at the merge step `s10`, so a run that
   never recorded state cannot cold-merge (audit GAP-13). Checkpoints are deliberately
   clock-free and `RUN_ID` is conventionally `ship-<issue-or-pr>`, i.e. **stable across
   attempts** — so this proves *"some attempt under this run-id reached s10"*, not *"this
   attempt did"*. A checkpoint left by an earlier aborted attempt still covers. The
   freshness that matters is supplied by step 5 instead, which binds to the live head SHA;
7. call GitHub's merge operation only when every prior gate passes;
8. once the merge lands, record it in the run's checkpoint (`checkpoint.mark_merged`:
   `merge: merged`, `s10` completed, `current_step` → `s11`, `stop_reason` cleared). The step is
   fail-soft and reported as `checkpoint_update` (#1448).

`--hotfix` bypasses both the merge window (step 2) and the gates-SHA requirement (step 5),
recording the bypass (`gates_sha.bypassed`, `reason: hotfix`). The gates-match decision is a
pure function (`ledger.gates_pass_for_head`); the command supplies the live head SHA and the
ledger records.

The checkpoint gate (step 6) is **enforced only when checkpointing is configured**
(`policy_pack.reports.checkpoint`); when absent it degrades to advisory and the merge
proceeds, preserving back-compat for flows that do not checkpoint. When enforced, the
decision is a pure function (`checkpoint.covering_checkpoint`) over the run-id (the gates-SHA
`run_id`, or `--run-id`) and the read checkpoint: a checkpoint for this run that reached
`s10` is `covered`; no/other-run checkpoint is `missing`; an under-`s10` checkpoint is
`stale-step`. `--no-checkpoint-gate` is the audited escape (requires a named `--operator`,
mirroring `--operator-override`) and records the bypass in `checkpoint_gate`.

A `--hotfix` bypass is **refused without a recorded justification** (audit GAP-11): the
night-window bypass is no longer reachable on the flag alone. The command requires exactly
one of (a) `--blocker-rule <id>` naming a `keel guard` rule that actually fires for the
issue (re-evaluated against the issue's title/labels), or (b) `--operator-override` with a
named `--operator`. The chosen justification is written to `hotfix_justification`
(`kind: matched-rule | operator-override`, plus `rule_id`/`matched` or `operator`) and
surfaced in the ledger, so every bypass carries machine-checkable evidence.

## Deterministic blocker ruleset

`keel guard` evaluates an issue against the configured blocker ruleset and returns the
matched rule ids. The matching is a pure function of the issue's title, its labels, and the
resolved rules (`guard.evaluate`); the command gathers the live issue facts (a fail-soft
`gh issue view`, or offline flags) and reads the rules. Rules resolve from
`policy_pack.blocker_rules` when present and fall back to built-in defaults when absent —
projects without any blocker config keep working unchanged. Each rule is a `label` match
(case-insensitive) or a `title-regex` match; the built-in defaults cover `\bhotfix\b`,
`\bsecurity\b`, `\bblocker\b` titles and the `blocker`/`hotfix`/`security` labels. This is
the rule layer that `keel merge --hotfix --blocker-rule <id>` validates against, so a
claimed blocker must actually match a rule before it can unlock the night-window bypass.

`keel claim` and `keel release` expose the same resource primitive for adapters that need
explicit orchestration, while `keel worktree-remove` owns the destructive cleanup guard:
the path must be nested under the repository root and registered in `git worktree list`
before removal.

## Run ledger block

Every command contract includes `run_ledger`. The ledger is the durable,
machine-readable run history that adapters use instead of parsing free-form PR or issue
comments. The default location is `.keel/state/run-ledger.jsonl`; projects can choose a
different local path with `policy_pack.reports.run_ledger`.

The block records:

- `schema_version: keel.run-ledger.v1`
- `format: jsonl`
- `path` and `path_source`
- `missing_handling: treat-as-empty`
- append owners (`ship`, `swarm-run`, `merge`) and offline readers (`morning`, `wrap`,
  `overnight`, `capture-verification`, `consent-verify`, `ledger`)
- `record_types` — the kinds this keel reads and writes (`ship_run`,
  `consent_delegation`, `jury_followup`)
- `default_read_record_types` — the kinds a reader is handed unless it asks for more
  (`ship_run`); see below
- `unknown_record_types: skip-with-warning` — see below

**Three record kinds.** `ship_run` is what `keel ship --live --append-ledger` writes (below).
`consent_delegation` is the operator's consent as a live `swarm-run` delegated it to its
workers ([#1400](https://github.com/berkayturanci/keel/issues/1400)); see
[swarm.md — Consent delegation](swarm.md#consent-delegation). It is written as two events,
never as an update of a line already written:

| field | type | meaning |
| --- | --- | --- |
| `schema_version` | `keel.run-ledger.v1` | |
| `record_type` | `consent_delegation` | |
| `event` | `delegated` \| `pull_request` | `delegated`: once per run, before any worker starts. `pull_request`: once per cluster whose worker opened its pull request |
| `swarm_id` | non-blank string | the run |
| `clusters` | non-empty list of distinct non-blank strings | the clusters the consent was delegated to |
| `scopes` | non-empty list, normalised (known scope names, canonical order) | the scopes each worker was handed |
| `operator` | non-blank string | who consented |
| `source` | non-blank string | where the consent came from (`flag`, `env`, `automation`) |
| `mode` | non-blank string | the consent mode (`explicit`, `standing`) |
| `delegated_at` | non-blank string | the consent record's timestamp |
| `recorded_at` | non-blank string | when this line was written |
| `pull_request` | `null` on `delegated`; on `pull_request` an object | `cluster` (one of `clusters`), `number` (positive integer), `branch` (`swarm/<swarm_id>/<cluster>`), `head_sha` (the commit the worker pushed), and an optional string `url` |

Each record carries the whole delegation, so a reader needs one line to answer for a pull
request. The validator is strict about every field above and tolerates a field it does not
name, so a later keel can add one without this one refusing the ledger. A malformed
`consent_delegation` record is refused like a malformed ship run — by every reader, since
every record of a known kind is validated.

`jury_followup` is the follow-up issue `keel merge` filed for the minor findings a `COMMENT`
jury consensus left, when `knobs.team.jury.comment_consensus` is what passed the gate
([#1570](https://github.com/berkayturanci/keel/issues/1570); see
[configuration.md](configuration.md#jurycomment_consensus--a-comment-panel-with-nothing-blocking)).
One per pull request and head: a retried merge finds it and reuses the issue.

| field | type | meaning |
| --- | --- | --- |
| `schema_version` | `keel.run-ledger.v1` | |
| `record_type` | `jury_followup` | |
| `pull_request` | object | `number` (positive integer) |
| `head_sha` | non-blank string | the head the jury verdict and the approvals answered for |
| `issue` | object | `number` (positive integer) and `url` (string or `null`) of the filed issue |
| `findings` | non-empty list of non-blank strings | the `<severity>: <message>` items the issue lists |
| `recorded_at` | non-blank string | when this line was written |

`merge` reads `jury_followup` records alone, to find one for the head it is merging.

**A reader is handed ship runs unless it asks for more.** `parse_records`/`read_records`
validate every known kind and return only the kinds the caller names, `ship_run` by
default. `consent-verify` asks for both kinds and `keel ledger` for every kind; every other
reader — `status`, `ship --append-ledger`, `merge`, `evidence-verify`, `scope-verify`,
`close-reconcile`, `dryrun-verify`, the capture commands, `keel-visual` — reads ship runs
alone, so a delegation record, which names a pull request and a head, can never be taken
for a ship run. Those that select by kind themselves (`latest_ship_run_for_pr`,
`gates_pass_for_head`, `capture_health_summary`, `status` history) do so too.

**keel older than 1.26.0 refuses a ledger holding a `consent_delegation` line**: those
readers refused any kind but `ship_run`. Since 1.26.0 an unknown kind is skipped with the
warning below, so a 1.26.x keel on the same checkout still ships and merges.

**Readers skip a record kind they do not know, so a later keel may add kinds.** The
ledger is append-only and shared by every keel that runs on a checkout, so a newer keel
can append a record an older one has never seen. Every reader — `ledger`, `status`,
`ship --append-ledger`, `merge`, `evidence-verify`, `scope-verify`, `consent-verify`,
`close-reconcile`, `dryrun-verify`, `capture-verify`, `capture-reconcile`,
`capture-land`, and `keel-visual` — skips such a record: it is never read as a ship run,
never counted, and never a reason to refuse the ledger. The CLI says so once per skipped
kind, on stderr, naming the kind and the line it was first seen on:

```text
warning: run ledger line 2: skipped record_type 'future_kind', which this keel does not know (a newer keel may have written it); later records of that type are skipped too
```

Only a record that *names* its kind is skipped. A line that is not JSON, not an object,
not `schema_version: keel.run-ledger.v1`, or has no `record_type` (or one that is not a
non-blank string) is still refused, and a record of a known kind is validated exactly as
before. The writer is not forward compatible in the same way: keel only ever appends a
kind it knows.

`keel ship --live --append-ledger` appends exactly one structured `ship_run` record after
the ship assessment succeeds. `keel ship --json` always includes the would-be record under
`result.run_ledger.record`; dry-run output never writes it. The record is consumer-neutral:
it stores command, target, optional issue/PR numbers, branch/head SHA, changed-file count,
gate summaries, verdict, risk/review/merge assessment, effective actor labels, issue
intake, and capture outcome. It does not store project labels, domain names, product
paths, or stack-specific fields.

`keel ledger <project.yaml> --root <repo> --json` reads the ledger offline and returns an
empty `records` array when the file is missing. It lists every kind it knows, as written,
with `record_types` counting each (`{"ship_run": 2, "consent_delegation": 1}`; the text
output's `by type` line); `capture_health` is computed from the ship runs alone. `morning`, `wrap`, overnight session
recaps, and capture verification should use this reader or the same contract path instead
of scraping closure comments.

The JSON payload also includes `capture_health` (`keel.capture-health.v1`), a
consumer-neutral summary derived from `ship_run.capture` blocks. It reports applied
capture, marker-only learning, durable-learning decisions, allowed skips by reason,
deferred capture, missing markers, and dry-run-safe reconcile commands. Missing ledger
files produce a clean empty summary. Malformed ledgers still block the reader instead of
guessing from comments.

## Capture block

Every command contract includes `capture`. It is the core post-merge capture contract that
adapters should use instead of re-deriving marker or verifier behavior from prose.

The block records:

- `schema_version: keel.capture.v1`
- stable marker format:
  `compound-learning: pr=<N> status=<applied|deferred|skipped:reason>`
- allowed statuses: `applied`, `deferred`, and `skipped`
- allowed skip reasons: `dry-run`, `deferred`, `merge-failed`, `recursion-guard`,
  `capability-unavailable`, and `no-policy`
- extension slots that may provide project-owned capture content: `capture` and
  `post-merge`
- fail-soft semantics: capture failure after a successful merge must not revert the merge
- recursion guard semantics: capture-on-capture work skips with `skipped:recursion-guard`
- durable-artifact safety: capture artifacts must pass through the run-ledger redaction
  contract before they are persisted
- learning-quality decisions: the marker is mandatory, while durable learning is optional
  and policy-driven. Core records one `capture.learning` decision:
  `create-learning`, `marker-only`, `defer`, or `duplicate`. Missing or disabled learning
  policy records `marker-only (policy-unavailable)` so routine merges still have an
  auditable marker without creating noisy durable learning. Projects can opt into
  `policy_pack.capture.learning.mode: create-learning`, `marker-only`, or `defer`; duplicate
  candidates are suppressed by a stable fingerprint over normalized title, labels, and
  changed files. The decision is stored in the structured run ledger and mirrored in the
  closure comment's Capture line.
- landing command, run at **s10 before the evidence gate**:
  `keel capture-land <project.yaml> --root . --pr N --issue N --onto <branch> --write` — writes
  the lesson from the pull request, its issue and the gates-pass recorded for its head, and
  pushes one commit carrying exactly that artifact **onto the pull request's own branch**, so
  the squash carries the lesson into `base_branch` with the work (#1203). It appends nothing to
  the run ledger: s11 records the capture after the merge with
  `keel ship --append-ledger --capture-artifact <path>`, which records a named artifact and
  writes none. A lesson a landing already put on the pull request is reused, never written a
  second time. Built with plumbing and
  no checkout (s2, `overnight` and `swarm` all run inside a worktree while the primary checkout
  holds the base). It is **not** a merge and touches none: `keel merge` remains the only path a
  pull request takes to the base branch. The head it produces is accepted for the review
  verdicts and gates-pass pinned to the head before it **only** when every commit in between
  has one parent, the `keel.capture-land.v1` marker, and exactly one path inside the sink. The artifact must sit inside the
  configured sink, not merely inside the repository. Statuses `landed`, `already-landed`,
  `not-required`, `no-artifact` and `would-land` exit 0; only `failed` exits 1, and the
  ship treats it as fail-soft — the landing runs before the merge, and a lesson that did not
  land is recorded in the closure rather than allowed to hold the work back. The commit's marker line is
  `keel.capture-land.v1: pr=<N> issue=<N> path=<path>`, so a history reader can tell a
  capture commit from a stray push. Because the push goes to the pull request's branch,
  base-branch protection never applies to it. Without `--onto` the push goes to the base
  branch, where a branch that requires pull requests refuses it — reported as `failed` with
  the server's reason and not retried.
- session-end verifier command: `keel capture-verify`
- post-merge recovery command: `keel capture-reconcile`
- reconcile plan guarantees: idempotent actions only, never reopen implementation, never
  push code, and never merge PRs

Core owns marker generation, validation, and offline verification. Projects own what to
learn; where it goes depends on whether they configure a sink. With
`policy_pack.capture.learning.sink`, **core** writes the file and fills
`capture.artifact` — `durable_artifacts.project_destination` on the capture contract
reads `sink`, and an adapter that writes its own artifact has it overwritten. Without
one it reads `extension-owned` and a `capture` or `post-merge` extension owns the
destination, which is the behaviour every project had before #1154. `keel capture-verify <project.yaml> --root <repo> --merged-pr <N>`
reads the configured run ledger and returns `complete` only when every expected merged PR
has exactly one valid marker. Missing, invalid, or duplicate markers make verification
`incomplete` and exit non-zero.

To harden the accounting against an agent dropping a merged PR from the args (GAP-8),
`--from-transport` derives the authoritative merged set from the host instead of trusting
`--merged-pr` (which still works and is added to the derived set). When the set is derived —
or any reconcile input is supplied — three additive cross-checks run over the same ledger:
`missing-marker` (a merged PR with no valid marker), `applied-without-artifact` (an `applied`
capture with no durable artifact reference, recorded via `keel ship --capture-artifact`), and
`reviewer-count-mismatch` (ledger `actors.reviewers` count exceeds the evidence-side
review-verdict count). The transport query and per-PR verdict fetch are fail-soft; offline runs
use `--merged-prs-json` and `--verdict-count PR=N` fixtures. Any finding exits non-zero in
addition to the base marker semantics.

Beside the findings the reconcile reports **notes**, which never fail the command. There is
one: `applied-elsewhere`, for an `applied` record whose `capture.artifact_scope` is `machine`.
That project's sink writes outside the checkout, so the absence of an artifact reference is
the sink's design rather than a lost file — `applied-without-artifact` is withheld for it and
the note is listed instead, in the human output as well as in `--json`.

`keel capture-reconcile <project.yaml> --root <repo> --merged-pr <N>` reads the same
ledger and returns a dry-run-safe recovery plan for merged PRs whose capture bookkeeping is
incomplete. It may plan idempotent actions such as emitting the missing marker, rerunning a
capture extension when policy and capability allow it, posting a closure summary, closing a
single unambiguous linked issue, or recording an allowed skip reason. Ambiguous links or
invalid/duplicate markers block the plan instead of guessing. Projects configured for
`policy_pack.capture.mode: marker-only` plan an `applied` core marker without requiring a
project capture extension.

## Closure comment block

`ship` contracts (both profiles) include `closure_comment`, the contract for the human-readable
"ship outcome" comment that the s11 step posts to both the issue and the PR. The comment is a
**mirror** of the `ship_run` ledger record, never a parser source — adapters read the ledger
(or `keel ship --json`'s `result.run_ledger.record`) for machine state and post the rendered
markdown verbatim for humans.

The block records:

- `schema_version: keel.closure-comment.v1`
- `comment_marker: <!-- keel.closure-comment.v1 -->`, rendered at the top of the
  comment so external evidence checks can distinguish the actual s11 closure comment from
  PR bodies, chat summaries, and automated assessment comments
- `heading` (`Ship outcome`) and the ordered `sections`: implementer, reviewers, tester,
  fix_rounds, pull_request, changed_files, docs_touched, capture, run_id, run_context,
  watermark
- a **Fix rounds** line after `tester`, listing who took each s9 fix round
  (`round 2: opus (gate)`) from the ledger record's `actors.fixers`. It is **omitted
  entirely** on a run that spent no fix round — most of them — so every existing line of
  every existing closure comment stays byte-identical, and it appears exactly when the
  implementer is no longer the whole answer: an escalated round was fixed by another seat,
  and a closure rendered from `actors.implementer` alone would say otherwise. `keel ship`
  populates it from `--run-events-file` through `keel.runcontrols.fix_attribution`
- the `run_context` section renders a deterministic **Run context** block appended after
  the `run_id` line, surfacing the s0 preflight as durable PR evidence: host agent,
  transport (`gh`|`mcp`), profile (`standard`|`compound`), jury mode
  (`off`|`advisory`|`gating`), and a consent summary (status + approved scopes). Its fields
  are listed under `run_context_fields` (`host_agent`, `transport`, `profile`,
  `jury_mode`, `jury_panel`, `implement_mode`, `implement_loop`, `consent`). Three of them
  render only when they have something to say: `jury_panel` adds the s7 panel-availability
  line (and its machine-readable marker) on a run that resolved a jury panel, and
  `implement_mode` / `implement_loop` add one **Implement:** line on a test-first or looped
  s4 run. The block
  is **additive** — the `comment_marker` and every existing line stay byte-identical, so the
  evidence verifier is unaffected. Missing fields degrade gracefully: host agent / transport /
  profile / consent status render `unknown`, jury mode renders `off`, an empty scope list renders
  `none`. The values come from the ledger record's `run_context` block, which `keel ship`
  populates from the resolved transport, the `--host-agent`/`--transport`/`--profile` inputs,
  the resolved jury mode, and the existing `--operator`/`--approve-scope` consent inputs
- the `docs_touched` section renders `- **Docs touched:** yes|no|unknown` directly after the
  Changed files block. Its value is derived deterministically and consumer-neutrally from
  `changes.files`: a file counts as documentation when any path component equals `docs`
  (case-insensitive) or its suffix is one of `.md`, `.mdx`, `.markdown`, `.rst`, `.adoc`.
  `.txt` is intentionally excluded (false-positive prone, e.g. `requirements.txt`); a
  text doc such as `docs/notes.txt` is still covered by the `docs/` directory rule. The
  set is intentionally project-neutral; custom documentation paths are a
  project-config/policy concern, not a core renderer concern. Missing/empty/non-list
  `files` (or a missing `changes` block) render `no`. A record whose `changes.unreadable`
  is `true` — git could not produce the file list at all — renders `unknown` instead, and
  the Changed files line renders `unreadable (git diff failed)` in place of a count: "no
  docs touched" is an affirmative claim, and it must not be made about a diff nobody could
  read
- the `watermark` section closes the comment: a keel signature after a `---` rule (see
  [badges.md](badges.md))
- `source: run-ledger ship_run record`
- `deterministic: true`, `consumer_neutral: true`, `mirror_not_parser: true`
- `renderer: keel.closure.render_closure_comment`
- `jury_label` (`AI Jury`) — the label appended to the Reviewers line when a reviewer agent
  is an AI-Jury participant

`keel ship --json` renders the comment under `result.closure_comment` whenever a ledger
record is present (`null` otherwise). Rendering is pure and deterministic: the project
codename comes from the record's `target`, not a baked-in literal; optional fields degrade
gracefully (no tester line, empty reviewers, no PR, `capture_status=None`). Identical records
always produce identical markdown.

## Canonical artifact renderers

`ship` contracts (both profiles) include `artifact_renderers`, the deterministic artifact
renderer contract for public GitHub/writeable outputs that agents previously had to compose
from prose. The renderer contract is consumer-neutral and tells adapters to post rendered
Markdown verbatim when available.

`keel ship --json` exposes six rendered bodies under `result.artifact_bodies`:

- `pr_body`: canonical PR description with Summary, Context / Root Cause, Changes Made,
  Testing, Fix evidence, Docs Impact, and a closing or reference line
- `issue_update`: stable issue progress/update comment with `keel.issue-update.v1`
- `review_verdict_template`: marker-based reviewer verdict carrying
  `keel.review-verdict.v1`, `reviewer: <id>`, and `head: <sha>` when available, plus
  optional `vendor: <id>` / `model: <id>` provenance lines for the
  `evidence_require_distinct_vendors` check
- `jury_verdict_template`: marker-based jury verdict carrying `keel.jury-verdict.v1` and
  `head: <sha>` when available. Its `AI Jury verdict:` line is the **panel's** consensus, never
  the run's gate verdict (#1429): without one it carries the placeholder
  `<PANEL_CONSENSUS — replace with the panel's APPROVE / REQUEST_CHANGES>`, which the evidence
  gate reads as no approval, so a template posted unfilled holds the merge with
  `jury-verdict-not-approved`
- `extension_result_template`: stable `keel.extension-result.v1` shape for slot/extension
  status, mode, summary, artifacts, and follow-up references
- `ship_provenance`: the `keel.ship-provenance.v1` stamp a live run posts on its own PR
  right after creating it — run id, issue, head, and the implementer's attribution labels
  as `keel.agents.attribution()` produced them. `keel.evidence.gate_decision()` arms the
  evidence gate on this marker **ahead of** the legacy branch-name regex, so a ship run is
  gated regardless of what its branch is called (see [evidence.md](evidence.md)). Post it
  with `keel post-comment --artifact ship-provenance`.

Three more renderers are in the contract's `artifact_renderers.renderers` but have no body
under `result.artifact_bodies`, because a dry assessment has nothing to fill them with — each
is rendered by the step that produces its content:

- `review_cycle_summary`: marker-based multi-reviewer summary carrying
  `keel.review-cycle-summary.v1` — one section per reviewer plus a Consolidated Summary whose
  severity histogram drives the merge recommendation (rendered via
  `keel review-cycle-summary`, used by `/keel:review-cycle` and `/keel:pr-loop`)
- `step_handoff`: stable `keel.step-handoff.v1` shape for step-to-step handoff status,
  summary, next step, and evidence ids
- `run_control_halt`: stable `keel.run-control-halt.v1` shape for budget, step-cap, or
  oscillation hard-halt reasons

Project customization changes the content supplied to these renderers through config,
policy, and extension results; it does not change the artifact shape. PR bodies remain
explicitly excluded from review/jury/closure evidence.

## Run controls block

Agentic and looping command contracts include `run_controls`, the pure-core guardrail
contract for bounded work. It is deterministic and count-based: keel does not use
wall-clock timeouts in the pure core. Adapters feed observed work events into
`keel.runcontrols.evaluate_run_controls`, and the evaluator returns either `pass` or a
fail-closed hard halt with a structured reason rendered through
`keel.artifacts.render_run_control_halt`.

The block records:

- `schema_version: keel.run-controls.v1`
- per-run budget units (`work_unit`) and the default maximum
- per-slot step caps for every extension slot, with explicit overrides for slots such as
  `fixloop`, `reviewers`, `tester`, and `test`
- deterministic oscillation checks for repeated identical actions and alternating
  non-converging diff fingerprints
- `hard_halts`: `run-budget-exceeded`, `step-cap-exceeded`, and `oscillation-detected`
- `fail_soft_preserved`: soft failures remain owned by their step; only budget/cap/
  oscillation breaches become hard halts

Run-control halt reasons are intentionally structured so operators and adapters can log,
post, or checkpoint the exact control, scope, observed value, limit, and action without
parsing prose.

`keel runcontrols` is the CLI enforcement surface for this block. It appends/evaluates the
run-events JSON file and exits non-zero on hard halt; `keel ship --run-events-file` stamps
the evaluated round counts and cap outcome into the `ship_run` ledger record.

The same events carry **who ran them**. An event may name a `provider`, the `attribution`
label `keel delegate run` computed for it, the fix-ladder `stage`, and its `round`;
`keel.runcontrols.fix_attribution` reads them back as `keel.fix-attribution.v1` — the
implementation actor, one record per fix round, and the deterministic `sentence` the s11
closure comment embeds ("implemented by agy, fixed by opus in round 2"). An escalated fix
round has a different actor from the implementer, and the closure has to be able to say so.

## Loop block

`keel loop brief` publishes `keel.loop.v1`: the pure-core answer to *is this s4 iteration
done, and if not, what does the next one read?*

- the **decision** — `done`, `continue`, `budget-exhausted` or `unconfigured`, a pure function of the
  iteration number, the gate outcomes and the policy. The loop judges the gates it can make
  green — the guard- and test-phase gates the command runner executed (`judged_phases`) — and
  `done` needs every blocking one of them green; a soft gate that failed does not hold the
  loop open; an agentic gate nobody ran, the jury under `--defer-jury` and a `pre-merge` gate
  are **deferred** (named in `decision.deferred`, never counted green, never holding the loop
  open — the phase that runs them decides); an empty report is refused; a judged blocking
  gate still red at `max_iterations` is `budget-exhausted`, which exits non-zero and blocks
  the issue rather than ending the loop as a pass; a judged blocking gate whose outcome says
  `unconfigured: true` (no command, or no gate planned) is `unconfigured` at any iteration —
  no iteration can turn it green — which also exits non-zero and names the gates in
  `decision.unconfigured` (#1364). The gate run is the judge, never the
  implementer's text.
- the **brief** — the base brief verbatim plus one appended section carrying the gate output
  as quoted data (blockquoted, a leading `#` or `>` escaped, the comment delimiters
  defanged, trailer keys inline-coded, each gate's output capped at `gate_output_max_bytes`),
  then the iteration's rules; the title is rendered as one backtick-free line, and a base
  that already carries the marker is refused. Deterministic: identical inputs render
  byte-identical text.
- the **policy** — `knobs.loop` and `--loop`, resolved as `keel ship` resolves them so the
  published `source` is the truth, or an explicit `--max-iterations` (1..10); a loop that is
  off is a refusal (`off`), as an unreadable config is (`no-config`), because a loop whose
  budget came from nowhere is a loop nobody bounded.
- the **record** — `run_context.implement_loop` on the ship ledger record: the policy and one
  entry per `--loop-iteration` (commit, `gates_ok`, implementer), `null` for a run that
  neither configured nor recorded a loop. Emit-only, like `implement_phases` — but checked:
  a SHA is 7–40 hex characters (recorded in lowercase), and a number recorded twice, or
  past the budget while the loop is on, is refused.

## Fix-loop block

`keel fixloop brief` publishes `keel.fixloop.v1`: the pure-core answer to *who fixes this
review finding, and with what words*.

- the **brief** — findings grouped by severity with `file:line` anchors, each reviewer's
  reproduction, the round and its budget, and the narrowed-re-review instruction the next
  reviewer is held to. Deterministic: identical findings render byte-identical text.
- the **escalation ladder** `implementer → gate → host`, a pure function of the round, the
  named unavailable providers, and the budget. Round 1 is `assignment.fix` (by default the
  alias `implementer`, resolved to the seat that implemented); a failed round escalates one
  rung; an unavailable rung is skipped; a repeated rung is dropped; a round past the last
  rung stays with the last usable fixer.
- the **budget**, unchanged at three review-fix rounds. Past it there is no fixer:
  `status: budget-exhausted`, and the command exits non-zero, which is the blocked-issue
  path. Every rung unavailable is `status: no-fixer`, the same fail-closed exit.
- the **dispatch** — the `keel delegate run --role fix` argv for the resolved seat, or
  `null` for a `kind: subagent` seat the host runs itself.
- **reviewer text is quoted data.** The brief becomes the fixer's prompt and findings are
  the one part of it keel did not write, so every reviewer-supplied string is rendered as a
  blockquote — one `> ` per line, the HTML-comment opener defanged, a leading `#` escaped, a
  line reading as one of the brief's trailer keys rendered as inline code, and the field
  capped. A finding cannot contribute a heading, a second brief marker or a forged trailer.
- a fourth status, `no-config`: `knobs.team.fix` decides whether the round goes back to the
  delegate or to the host, so an unreadable project config is a **refusal** (non-zero), not
  a silent fallback to the host. `--no-project` is the deliberate opt-out.

Severity semantics are `keel.findings`': `critical`/`major` block, `minor` is a gated
suggestion, `nit` is advisory. The fix loop has no severity vocabulary of its own.

## Work Creation Policy

Signal-driven commands that can open follow-up work (`regression`, `review-all-day`,
`coverage`, `deps-audit`, and `flake-audit`) expose `work_creation_policy` through their
scan or reporting contract. This is the shared pure-core policy for deciding whether a
signal becomes a new issue.

The block records:

- `schema_version: keel.work-creation.v1`
- transient filtering defaults: minimum occurrences and minimum confidence
- dedupe keys: explicit `dedupe_key`, normalized title, and near-text similarity
- per-cycle issue creation limit and the `limit-reached` outcome
- the stable decision vocabulary: `create`, `suppress-transient`,
  `suppress-duplicate`, and `limit-reached`

Adapters should route all signal-driven issue creation through
`keel.workcreation.evaluate_candidates`. Transient signals are suppressed before any issue
write, duplicates are checked against open work, and once the per-cycle creation cap is
reached later eligible candidates receive `limit-reached` instead of creating more issues.
The core policy is consumer-neutral; command-specific issue titles, labels, and body
templates remain owned by the command contract and project policy.

## Agent output provenance block

Every command contract includes `agent_output_provenance`, the deterministic structural
containment contract for text or findings produced by another agent. Keel treats prior
agent output as data, not instructions. Adapters that pass reviewer, jury, handoff, or
feedback material downstream should carry the provenance tag with that material instead
of allowing the block to expand the next agent's authority.

The block records:

- `schema_version: keel.agent-output-provenance.v1`
- `trusted_as_instructions: false`
- `default_role: untrusted-agent-output`
- source fields: `agent_id`, `step_id`, `vendor`, and `model`
- capability-scope rule: tagged content cannot expand downstream capabilities
- consumers: findings, step handoffs, review verdicts, jury verdicts, and feedback
  workflows

Findings emitted through structured command results and handoffs built by the step
verification helper carry this tag by construction. The tag is not a jailbreak detector or
content filter; it is a consumer-neutral boundary that preserves provenance and keeps
capability scope explicit.

## Resource claims block

Every command contract includes `resource_claims`, the deterministic single-host mutual
exclusion primitive for work that must have one owner at a time. A resource claim uses an
atomic `mkdir` directory creation under the caller's chosen lock root. If the resource is
already held, the primitive returns structured feedback instead of aborting the process, so
callers can back off, retry, or continue with other work.

The block records:

- `schema_version: keel.resource-claim.v1`
- `scope: single-host`
- `primitive: mkdir`
- `deny_mode: structured-feedback`
- statuses: `granted`, `denied`, `released`, `missing`, and `not-owner`
- `merge_lock_consumer: true`

`deny_mode: structured-feedback` covers **contention**, not I/O: a resource someone else
holds comes back as a `denied` result, while a filesystem failure taking or releasing a
claim raises, so `denied` keeps meaning "held by another owner" for callers that back off
and retry on it. A failure *after* the claim directory is created — an unwritable `.keel`,
a full disk — unwinds the half-built claim before the error propagates, because a claim
directory with no `owner.json` reads as held by `<unknown>`, denies every later claim, and
nothing releases it (#1077).

That unwind removes **only the directory the failing call itself created**. It cannot go by
the owner name — an owner is a name, not a claim id, so a claim taken behind us can carry
the same one — nor by "the claim is ownerless", which is also how another caller's claim
reads between its `mkdir` and its finished `owner.json`. The claim directory's identity
(`st_dev`, `st_ino`, and the birth time where the platform reports one) is recorded right
after the `mkdir` and re-checked before anything is removed, with the directory held open
meanwhile so its inode cannot be recycled; a claim that by then names a different owner is
left alone as well. The owner file is unlinked through that open descriptor, so it is bound
to the recorded inode; a directory has no by-descriptor removal in POSIX, so the `rmdir` is
by name with the identity re-read right before it — what that last instant can still take is
another caller's *empty* claim directory created between the two calls, since `rmdir` refuses
a non-empty one. The same floor applies between the `mkdir` and the pin: anything already in
the directory the pin latched is treated as contention (`denied`, nothing unwound), and only an
empty stranger's directory taken in that instant cannot be told from ours. The owner file itself is created exclusively through that descriptor, so a claim taken
underneath while the directory is being initialised is never overwritten: the create fails and
the caller sees contention (a file already there) or the original I/O failure (our directory
gone). A directory that cannot be listed is an I/O failure too, not an empty one. On Windows,
where a directory cannot be held open, the check rests on `stat` alone, the create is by name
but still exclusive, and the unwind removes no file — only an empty directory — so a torn owner
file of our own stays as the documented leak. This is a single-host primitive, not a distributed lock.

The unwind is best-effort, so a claim can still be left held by `<unknown>`: an unmaskable
kill (`SIGKILL`, container teardown, power loss) where no handler runs, a cleanup that
cannot finish (the directory unwritable, a stray file the failed step left behind), or one
the handler declines because the path no longer answers with the identity it recorded.
Clearing whatever is left is the caller-owned stale recovery — `keel release <resource>`
with no `--owner` is the deliberate any-owner escape, in all three cases.

The existing merge lock keeps its previous public behavior: it still raises `LockError`
when the merge resource is already held, while internally using the same claim/release
primitive. Stale recovery remains caller-owned because keel does not assume a distributed
lock manager or multi-host coordination layer.

## Step verification block

`ship` contracts (both profiles) include `step_verification`, the deterministic
no-premature-termination contract for the fixed backbone. The block keeps step completion
separate from private chat: an adapter may mark a step successful only when it has a
structured handoff object with `schema_version: keel.step-handoff.v1`, status `complete`,
and the canonical `keel.step-handoff.v1` marker rendered by
`keel.artifacts.render_step_handoff`.

The block records:

- `schema_version: keel.step-verification.v1`
- `fail_closed: true`
- `no_premature_termination: true`
- `handoff_schema`: the required handoff fields with their JSON types, the renderer, the
  marker, and the two rules that go past the field list —
  `rendered_body_matches_fields` and `completed_step_claims_required_evidence`
- `steps`: every `s0`–`s12` backbone step with the evidence ids that must be `ok`
  before that step can transition as successful

### The handoff schema is checked whole

`handoff_schema.required_fields` and `handoff_schema.fields` are rendered from
`keel.stepverifier.HANDOFF_FIELDS`, the single declaration
`keel.stepverifier.build_handoff` builds the document from. Producer, published contract,
and verifier read one list, so the verifier cannot fall behind the schema — it once checked
`schema_version` and `step_id` while the renderer emitted ten fields, which let a handoff
carrying nothing but a constant and a step id pass (#1101).

| field | type | null allowed | notes |
| --- | --- | --- | --- |
| `schema_version` | string | no | must equal `keel.step-handoff.v1` |
| `step_id` | string | no | must equal the step being verified |
| `step_name` | string | no | must equal the backbone's own name for that step |
| `status` | string | no | a step transitions as success only on `complete` |
| `summary` | string | no | non-blank |
| `evidence_ids` | array | no | every entry a non-blank string; see below |
| `next_step` | string | yes | |
| `producer` | string | yes | when named, must equal `provenance.source.agent_id` |
| `provenance` | object | no | a canonical `keel.agent-output-provenance.v1` tag |
| `rendered` | string | no | see below |

A missing, null, wrongly-typed, or blank field is refused **by name**
(`handoff field missing: summary`), so the refusal says what to fix.

Three checks go past presence:

- **`rendered` must be the canonical rendering of the handoff's own fields.** The marker is
  a substring an agent can type; the rendering of *these* fields is not. `keel step-verify`
  re-renders the handoff through `keel.artifacts.render_step_handoff` and compares, which
  refuses a body pasted from another step, or one whose prose disagrees with the structured
  fields.
- **`provenance` must be a canonical untrusted-output tag bound to this step** — the
  `keel.agent-output-provenance.v1` schema, the untrusted role,
  `trusted_as_instructions: false`, `can_expand_capabilities: false`, and `source.step_id`
  equal to the step. `source.agent_id` must name someone — a non-blank string — whether or
  not the handoff sets `producer`, and must equal `producer` when it does. **Canonical
  means the whole shape `keel.provenance.source_tag` emits**, so the tag also carries
  `source.vendor` and `source.model` (a string or `null`) and
  `capability_scope.allowed_capabilities` and `.unknown_capabilities` (lists, possibly
  empty); a tag missing any of them is refused by name. Values beyond those types are not
  checked, and *extra* members are allowed through — a tag carrying a key this version has
  not heard of is a newer producer, not a forgery. A producer written in another language
  can build the tag from this paragraph alone. The evidence chain downstream reads it; an
  arbitrary object under `provenance` answers "who says so?" with nothing.
- **A `complete` handoff must claim every evidence id its step requires.** The
  required-evidence check reads a separately supplied report; this one binds the handoff to
  it, so a step cannot report finished work while naming no evidence for it. Each unclaimed
  id is named (`handoff claims no evidence id: review-verdict-2`). A step the contract
  requires no public evidence from — every backbone step except `s7`, `s8` and `s12` —
  legitimately carries an empty list, and the canonical renderer emits one.

The required evidence ids are derived from the same `review_merge_contract` and public
evidence contract used by `keel evidence-verify`. Review verdict evidence is attached to
`s7 review`; gating jury evidence is attached to `s8 test`; closure comments are attached
to `s12 close`. Steps without public GitHub evidence still require a complete structured
handoff, so a generated command cannot silently terminate a step *it claims to have run*.

`keel step-verify` is the CLI enforcement surface for this block. Adapters persist the
canonical handoff JSON and run the verifier before advancing each backbone transition.

**What the verifier does and does not prove.** It is **per-step and stateless across
steps**: it validates the handoff it is given — every field of the schema above, its
status, its rendering, and its provenance — plus mapped public evidence for
`s7`/`s8`/`s12`. It does **not** check that earlier steps happened.
`keel step-verify --step s10` returns `pass` against a well-formed s10 handoff with **no
s7 or s8 handoff in existence**, and the handoff is written by the same agent invoking the
check. So *ordering* — "s10 cannot be reached without s7 and s8" — is enforced by adapter
prose, not by this command.

The **merge itself is not exposed** by that gap: `keel merge` independently requires posted
review/jury evidence bound to the live head, a gates-pass for the exact head SHA, and the
covering checkpoint below. **`s11`/`s12` ordering is advisory** — `closeorder.reconcile` is
a post-hoc reader, not a gate. Making it a core gate is tracked separately; until then this
paragraph is the contract, and it says advisory.

## Evidence block

`ship` contracts (both profiles) include `evidence`, the deterministic pre-merge evidence
set derived from the resolved `review_merge_contract` plus the closure-comment contract.
Adapters and CI use it to prove that a ship run completed its public review/closeout
artifacts instead of trusting a private chat summary.

The block records:

- `schema_version: keel.evidence.v1`
- `accepted_sources`: trusted PR/issue comments with `keel.closure-comment.v1`,
  trusted PR comments or reviews with a reviewer verdict, and trusted PR comments with a
  jury verdict. **Closure fidelity:** when a `ship_run` ledger record exists for the PR, the
  posted closure body must match the canonical render of that record after whitespace
  normalization, so a marker-bearing but stale or contradictory body fails; with no record
  the closure check stays marker-only. Live GitHub payloads are trusted only when their
  `author_association` is
  `OWNER`, `MEMBER`, or `COLLABORATOR`. Explicitly untrusted associations are rejected
  even for bot authors, and enforced evidence rejects fixture payloads that omit
  `author_association`.
- `not_accepted`: PR body, chat summaries, untrusted public comments, and the automated
  `keel ship` assessment comment
- `required`: stable ids such as `closure-comment-pr`, `closure-comment-issue`,
  `review-verdict-1`, `review-verdict-2`, and `jury-verdict` when jury is gating
- `dry_run_disables_gating: true` and `fail_closed: true`
- `require_distinct_vendors`: reflects the effective `evidence_require_distinct_vendors` —
  the knob when set, otherwise `false` on every tier, because the knob is opt-in (#1065) —
  or the `--require-distinct-vendors` flag. When `true`, each required review
  verdict must carry `vendor:` provenance and no two may share a vendor; a missing or
  duplicate vendor yields a blocking `review-vendor-distinctness` finding. The check is
  jury-agnostic — it reads only the verdict provenance fields and imports no review vendor.
- **Attribution label** (default on when the gate is enforced): the PR must carry at least
  one mandatory `agent:<vendor>` attribution label (the labels keel computes for the
  effective implementer). A missing label, or — when a `ship_run` ledger record exists — a
  label vendor that contradicts the record's implementer vendor (`actors.implementer`),
  yields a blocking `attribution-label` finding. With no ledger record only the presence
  check runs; when PR labels are unavailable the check is skipped (back-compat), and it is
  suppressed under `--dry-run`. This keeps cross-vendor morning/wrap stats honest by
  confirming the attribution labels were actually applied and match the ledger implementer.

`keel evidence-verify <project.yaml> --pr <N>` reads those public artifacts through `gh`,
derives the current PR tier from the live changed-file list, binds verdict evidence to the
current PR head, rejects explicitly untrusted comment authors, and exits non-zero when
required evidence is missing. Reviewer evidence must carry `keel.review-verdict.v1` plus
a stable `reviewer: <id>` field; jury evidence must carry `keel.jury-verdict.v1`. When
the PR head SHA is known, those comments must also carry `head: <sha>` unless the source
is a formal PR review whose `commit_id` matches the head. The verifier may use the PR body
only to infer a linked `Closes #N` issue; the body itself never satisfies evidence.
Explicit operator deferrals must be passed as
`--deferral <id|kind|all>` and should be recorded in the PR/issue conversation before
branch protection is bypassed.

## Panel-sourced review evidence

The evidence block above describes the same required *shapes* whether a tier's reviewers
are host seats or the cross-vendor panel — what changes is who produces them, and that is
a config decision, not a contract one.

A project sets `knobs.team.review.by_tier."<tier>": jury` (the string `jury` in place of a
seat list) to make the panel that tier's whole review. `assignment.review_panel` then reads
`jury` instead of `reviewers`, and `keel review --from-jury <report.json>` is the command
that turns an ai-jury JSON report (`jury --format json`, report schema 1.1+) into the
contract's artifacts: one head-pinned `keel.review-verdict.v1` per panelist ballot that
counts as a review (ai-jury `is_review`) — carrying the `vendor:` and `model:` that
produced that ballot — plus the panel's own `keel.jury-verdict.v1` consensus record,
posted in the same call so both bind to the same
head SHA. `--reviews` and `--from-jury` are mutually exclusive: the bundle is the host's or
the panel's. The `--json` result adds a `panel` block (`ballots`, `size`, `vendors`, and
the **verified** consensus `findings` in keel's severity vocabulary), which is the
[fix-loop block](#fix-loop-block) input — it is already the `{"findings": […]}` envelope
`keel fixloop brief --findings` reads.

The evidence set reflects the choice in its item descriptions rather than its ids. Measured
on a tier-3 PR: a panel tier requires `review-verdict-N` items described as *"Distinct
posted ai-jury panelist verdict for the current PR"* plus a required `jury-verdict`; a tier
staffed with named seats requires `review-verdict-N` items described as *"Distinct posted
s7 reviewer verdict for the current PR"*. Where the panel is the review its declared size
is the required verdict count, and the per-run jury flags cannot take it away —
`--no-jury` / `--jury-advisory` land in `assignment.warnings` unapplied, because a tier
whose only review is the panel would otherwise require no review evidence at all.

**keel's own project config does not use this.** `projects/keel.yaml` staffs tier 3 with
three named seats (`claude`, `agy`, `subagent:opus-reviewer`) and `jury.mode: advisory`,
and records in the file why the switch is deliberate and still pending. The paragraphs
above describe a mechanism available to consumers, not keel's current posture.

## Branch-scope verification

`keel scope-verify <project.yaml> --pr <N>` is keel's enforceable defence against branch
contamination. The implementer's **declared** in-scope files are persisted into the
`ship_run` ledger record (`declared.files`) by `keel ship --append-ledger --declared-file
<path>`. `scope-verify` reads the most recent ship-run record for the PR, fetches the live
PR diff through `gh`, and compares the two via the pure `keel.scope.verify` function:

- files in the diff that are also in the declared set are `in_scope`;
- files matching the project's `docs_gate_paths` globs are `docs_exempt` allowed extras;
- any remaining diff file is `scope_creep` and fails the check (exit non-zero), named in the
  output;
- with no declared scope recorded for the PR the command is an advisory pass (exit 0,
  `note: no declared scope recorded`) — back-compat for flows that never recorded a scope.

The operator escape hatch mirrors `evidence-verify`: `--deferral scope-waived` (or `all`)
accepts scope creep for a single run and should be recorded in the PR/issue conversation.

## Branch-contract verification

`keel verify-branch <project.yaml> --pr <N>` makes keel's s2 branch contract enforceable: cut
the work branch off an up-to-date `origin/<base_branch>`, keep the work in one repo-nested
gitignored linked worktree per issue, and never mutate the operator's primary checkout. The
comparison is the pure `keel.branchscope.verify` function over gathered git facts; the CLI
collects those facts through the thin `git`/`gh` wrappers, fail-soft.

Two checks compose into one `ok`/`stale`/`contaminated` verdict:

- **Base ancestry** — the PR head's merge-base with `origin/<base_branch>` must equal the
  current base tip or sit within `--tolerance` commits behind it (default `5`, `0` strict).
  Beyond the tolerance the branch was cut from a stale base → `stale`, fail (exit non-zero).
- **Worktree isolation** — locally, the working branch must live in a linked worktree nested
  under the repo root; a primary-checkout edit or an out-of-tree worktree is `contaminated`,
  fail. In CI / PR-only mode there is no local worktree, so the check is N/A and skipped.

When a fact cannot be resolved (a transient `git`/`gh` gap) the relevant check is an advisory
skip rather than a hard block. `--allow-stale-base` is the operator escape (consent scope
`git`): it downgrades a stale-base failure to an advisory pass and records the downgrade in the
report's `note`. It should be recorded in the PR/issue conversation like any other escape.

## Progress status surface

`keel status <project.yaml> --root <repo> --json` exposes the
`keel.progress-status.v1` snapshot surface. It is intentionally not a realtime daemon.
The command reads the latest checkpoint plus the structured run ledger and reports the last
safe boundary known to keel.

The snapshot includes:

- `status`: `no-active-run`, `active`, `waiting`, `interrupted`, or `completed`
- `current`: active issue, step, PR, branch, worktree, head SHA, and wait reason when a
  checkpoint exists
- `history`: shipped, blocked, deferred, and skipped counts plus item summaries from the
  run ledger
- `capture_health`: the same ledger-derived capture-health summary used by `morning` and
  `wrap`; `needs-reconcile` means at least one marker is missing or a deferred capture can
  be reconciled
- `next`: the next queued issue when the checkpoint queue names one
- `orphans`: live branches/PRs covered by neither the checkpoint nor any ledger record
  (audit GAP-13, advisory). Adapters pass live references with `--live-branch`/`--live-pr`;
  the decision is pure (`checkpoint.find_orphans`). An orphan is the git/transport-side of
  the missing-checkpoint hazard — a PR or branch keel has no covering state for.

Human-readable output is ordered by actionability: current issue/step/wait reason first,
then PR/branch, shipped/blocked/deferred/skipped counts, capture health, and next item.
This lets an operator check long-running work-block progress without scraping chat logs or
PR comments.

## Checkpoint block

Every command contract includes `checkpoint`. The checkpoint is the durable current
resume point for an active work-owning run. It is intentionally separate from the run
ledger:

- the run ledger is append-only history and shipped-run evidence;
- the checkpoint is a replace-in-place state file for the latest safe step boundary.

The default location is `.keel/state/checkpoint.json`; projects can choose a different
local path with `policy_pack.reports.checkpoint`. The contract records:

- `schema_version: keel.checkpoint.v1`
- `format: json`
- `path` and `path_source`
- `missing_handling: no-checkpoint`
- write owners (`ship`, `work-block`, `overnight`)
- the `checkpoint` reader/writer command and the `resume` dry-run command
- every backbone step id, whether it is a safe resume boundary, and the idempotent
  resume action for that boundary

Adapters should write a checkpoint at step boundaries, after the step's live state is
known and before moving to the next step. The checkpoint stores the run id, command,
target, issue queue, current and completed step ids, branch/worktree/PR/head SHA
identifiers, last gate/review/check markers, merge/capture/close state, and a repeat
policy. That policy is conservative: never repeat a merge when live PR state is already
merged, use idempotent anchors or skip duplicate comments, and refuse to continue when a
recorded worktree path conflicts with live state.

`keel resume <project.yaml> --root <repo> --json` reads the checkpoint and returns a
dry-run resume plan. It never mutates git, files, GitHub, comments, or releases — but it
does **read** them: the live PR state, whether the recorded worktree still exists, and the
branch's actual head are observed from `gh`/git, not taken on trust. `--live-pr-state` and
`--live-worktree-state` **override** what is observed (the offline and fixture path), and
`--no-observe` disables reading entirely. An unreadable `gh` yields `unknown`, never
`missing`: failing to reach GitHub is a fact about the runner, not about the PR. When the
branch head differs from the one the checkpoint recorded, the plan carries a warning — the
recorded context may be stale — without blocking, since a legitimate push before a crash is
the usual cause and the merge gate binds to the live head regardless. Missing checkpoints
return `status: no-checkpoint`. Ambiguous state, such as a checkpoint that names a PR or
worktree that live state reports missing, returns `status: ambiguous`, exits non-zero,
and includes the reconcile action to perform before retrying. If a PR is already merged,
resume moves to capture or closeout and does not repeat the merge.

## Work-block block

`work-block` and `overnight` session contracts include
`session_contract.work_block`, the shared queue primitive for multi-issue runs. It keeps the
daytime and overnight flows from duplicating queue-driving logic.

The block records:

- `schema_version: keel.work-block.v1`
- `mode`: `daytime` for `/keel:work-block`, `overnight` for `/keel:overnight`
- queue inputs: explicit issue numbers or a project queue selector
- deterministic ordering: explicit issue numbers keep the provided order; selectors sort by
  project policy
- readiness refresh before each child `ship` handoff
- per-issue isolated branch/worktree lifecycle
- inherited child `ship` invariants: consent scope, capture contract, run ledger append,
  merge lock, and merge-window recheck
- final report buckets: shipped, PR-opened-not-merged, deferred, blocked, skipped, and
  needs-input
- stop conditions including consent gaps, needs-input, blocked findings, window close,
  time budget, max items, and user cancellation

`/keel:work-block` is the daytime mode: the operator may approve or redirect between items,
and needs-input/consent gaps stop for operator attention. `/keel:overnight` reuses the same
primitive but keeps its unattended/no-night-merge policy.

## Issue intake block

Work-owning commands expose `issue_intake` before branch/worktree creation or implementation.
Adapters should pass the selected issue title, body, and labels into `keel plan` or
`keel ship` using `--issue-title`, `--issue-body`, and repeated/comma-separated
`--issue-label` flags. The core then classifies readiness as one of:

- `ready` — objective, deliverable, and acceptance criteria are present; code mutation may
  start after the other gates pass.
- `needs-input` — missing or ambiguous scope; adapters must ask the generated questions
  and must not mutate code for that issue.
- `blocked` — a dependency or waiting condition is present; adapters must not mutate code.
- `out-of-scope` — an out-of-scope label; a **title** opening with `Out of scope`,
  `Not planned`, `Wontfix` or `Not in scope`; or a sentence anywhere in the body
  naming the issue itself — `this issue is out of scope`. The short form is the
  title's alone: in a body it cannot be told from a boundary (`Out of scope for v1:
  the Android client.`) or a carve-out (`Not in scope for Windows.`). The body requires the issue to be
  named, because `Out of scope: mobile UI` and `Out of scope: closing` are the same
  string and only one of them is a verdict. A section whose heading *starts with*
  `Out of scope`, `Non-goals`, `Not in scope` or `Not in this change` has its own prose
  dropped, because it bounds the change; a nested heading under it is read on its own
  merits, which is safe because a bullet there naming no issue matches nothing. Everything
  else is read,
  heading text included, so `## Decision — this issue is out of scope` is a verdict. A
  close-reason heading (`## Not planned`, `## Status`, `## Decision`) is **not** an
  exclusion. Adapters must not mutate code.

The block records `blocking`, `enforcement` (`enforced` when a live command has explicit
issue context and will refuse on non-ready intake, `non-blocking` otherwise), `objective`,
`deliverable`, `acceptance_criteria`, `risk_tier_inputs`, `required_docs_tests`,
`missing_info`, `blockers`, `questions`, and a compact `ledger_record`. When a live `ship` or
`implement` run refuses on non-ready intake under `--json`, the payload also includes a
top-level `error` string (`issue intake: <status> — <reason>`). Work-block commands
such as `overnight` should skip non-ready issues and
continue with the next ready issue when their queue policy allows it. This mirrors a human
teammate's readiness discipline: clarify the ticket before starting work, and preserve the
clarification trail in the run ledger.

## Dry-run result records

`keel ship --dry-run --json` (in either profile, e.g. with `--compound`) adds a `result` object
with deterministic data:

- changed files and changed-file count
- issue intake readiness and ledger record
- would-be run-ledger append record and resolved ledger path
- gate outcomes and normalized findings
- aggregate verdict
- risk tier, reviewer count, window state, CI state, and merge decision

This result contract is intentionally deterministic so parity tests can compare adapter
behavior without creating branches, posting comments, or merging PRs.

Standalone commands also emit deterministic result records:

- `implement` shows the issue target, base branch, branch/worktree path patterns, resolved
  delegate override or project-routing source, and the handoff commands. It never marks
  standalone implement as a merge path.
- `ci-check` shows the selected PR target, configured workflow map, latest-run context
  shape, diagnostic classifications, the selected GitHub transport, and the next-command
  routing recommendations. It is read-only and proposes at most one fix.
- `morning` shows the brief target/window, generic report sections, selected GitHub
  transport, project-declared health providers, priority sources, report destinations,
  capture-health summary, and the shared deferral queue. It does not run project health
  commands, write capture artifacts, or write reports in dry-run output. Missing optional
  provider capabilities are reported as
  `unavailable`, not as a successful empty health section.
- `wrap` shows linked-worktree and base-branch guards, configured gate source, commit and
  ready-PR conventions, session recap destination, capture-health summary, and the shared
  deferral queue. It does not run gates, commit, push, open a PR, write capture artifacts,
  or write reports in dry-run output.
- `overnight` shows merge-window mode sourced from `keel window`, no-night-merge policy,
  ship handoff, priority queue shape, session or morning report destinations, stop
  conditions, and the shared deferral queue. It does not spawn ship runs, create PRs,
  merge, or write reports in dry-run output.
- `pr-loop` shows the feedback workflow policy for PR targeting, comment sources, CI
  re-checks, fix-loop budget, reviewer fan-out, summary comments, and merge handoff. It
  does not commit, push, post comments, or merge in dry-run output.
- `review-cycle` shows the feedback workflow policy for multi-PR sequencing, reviewer
  isolation, posting mode, severity histogram handling, fix-loop budget, completion marker,
  and no-merge/no-formal-approval invariants. It does not commit, push, post comments, or
  merge in dry-run output.
- `regression` shows the canonical base scan target, clean-tree preflight, read-only
  worktree requirement, area policy source, confidence filtering, dedupe behavior, issue
  lock, ship handoff, final report sections, and issue-write safety. It does not edit code,
  push, merge, or open issues in dry-run output.
- `review-all-day` shows the merge-window-aligned span inputs, trunk plus active branch
  scope, remote-ref default, batch/fan-out threshold, file-boundary diff truncation,
  serious-finding filter, exact issue title prefix, dedupe behavior, final report sections,
  and issue-write safety. It does not edit code, push, comment on PRs, merge, or open
  issues in dry-run output.

Reporting commands expose `reporting_contract` records through `keel plan --command ...`
so adapters can preserve legacy report behavior without copying project-specific policy into
keel core:

- `coverage` declares the `COVERAGE-<PR>-` first-line anchor, one-comment-per-PR
  idempotency, update-in-place behavior, the no-duplicate rule when update is unavailable,
  `coverage-regression` label handling, skipped unwired tools, and fatal real coverage
  command failures.
- `deps-audit` declares the exact `deps-audit: <DATE>` tracking issue title, the
  `DEPS-AUDIT-<DATE>-` run anchor, append-per-run comments, skipped per-ecosystem
  degradation, severity/security-only arguments, and no auto-applied fixes.
- `flake-audit` declares the `FLAKE-AUDIT-<DATE>-` run anchor, one-issue-per-flake
  dedupe title, across-run-disagreement-only classification, `fail_count >= 3`, consistent
  failure exclusion, degraded run-level limitations, and no auto-disable behavior.

Each reporting contract also names the deterministic renderer + marker for its comment body —
`render_coverage_delta`/`keel.coverage-delta.v1`, `render_deps_audit`/`keel.deps-audit.v1`,
`render_flake_audit`/`keel.flake-audit.v1` — so the adapter renders via `keel render-report
--kind <kind>` and posts verbatim instead of composing the tables in prose. The `scan_contract`
(`regression`, `review-all-day`) likewise exposes a `scan_finding` renderer
(`render_scan_finding_issue`/`keel.scan-finding.v1`) for per-finding issue bodies, and the
`triage` command's `triage_contract` exposes `render_triage_audit`/`keel.triage-audit.v1` for
its label-only audit comment.

## Workflow profiles

Workflow profiles let command variants stay directly invokable without copying an entire
adapter body.

`ship` (default, or `--profile standard`) uses:

- `workflow_profile.profile: "standard"`
- no step overrides

`ship --compound` (`--profile compound`) uses:

- `workflow_profile.profile: "compound"`
- `workflow_profile.inherits: "ship"`
- `workflow_profile.first_class_variant: true`
- shared primitives for selection, branching, worktree safety, guard, classification, CI,
  tests, merge-window/merge-lock safety, capture markers, merge, and closeout
- compound overrides for `s4 implement`, `s7 review`, `s9 fixloop`, and `s11 capture`

The graph marks each backbone step with `profile_step`, so adapters can tell which steps are
standard and which are compound without reparsing Markdown.

Standalone direct-use commands use first-class profiles too:

- `implement` uses `workflow_profile.profile: "standalone-step"` and inherits `ship.s4`.
  Its shared primitives include issue targeting, branch/worktree planning, implementer
  routing, operator consent, and handoff to `ship` or `pr-loop`.
- `ci-check` uses `workflow_profile.profile: "standalone-diagnostic"`. Its shared
  primitives include GitHub transport, check runs, latest-run context, log diagnostics,
  read-only behavior, and routing recommendations.
- `morning` uses `workflow_profile.profile: "daily-brief"`. Its shared primitives include
  date/window handling, the deferral queue, shipped-since-last-brief and GitHub summaries,
  capture health, project health providers, priority sources, ranked focus, and report
  output.
- `wrap` uses `workflow_profile.profile: "session-wrap"`. Its shared primitives include
  linked-worktree and base-branch preflights, configured gates, conventional commits, ready
  PR creation, session recap, capture health, the deferral queue, and operator consent.
- `overnight` uses `workflow_profile.profile: "session-overnight"` and inherits `ship`.
  Its shared primitives include merge-window handling, ship handoff, priority queue,
  per-issue worktrees, no-night-merge policy, blocker policy, session reports, the
  deferral queue, stop conditions, and operator consent.
- `pr-loop` uses `workflow_profile.profile: "feedback-loop"` and inherits `ship.s6-s9`.
  Its shared primitives include linked-worktree preflight, GitHub transport, reviewer
  isolation, CI re-checks, fix-loop behavior, summary comments, and operator consent. Its
  merge behavior is a handoff, not an in-command merge.
- `review-cycle` uses `workflow_profile.profile: "review-feedback"` and inherits
  `ship.s7-s9`. Its shared primitives include multi-PR targets, reviewer isolation,
  posting mode, the severity histogram, fix-loop behavior, completion markers, and
  operator consent. It never merges or posts formal approval.
- `coverage`, `deps-audit`, and `flake-audit` use `workflow_profile.profile: "reporting"`.
  Their shared primitives include project policy, GitHub transport, codename anchors,
  dedupe, dry-run no-mutation guarantees, ship handoff, and operator consent.

## Feedback workflows

`pr-loop` and `review-cycle` share ship's reviewer-isolation and fix-loop primitives, but
their behavior is represented separately in the `feedback_workflow` contract:

- `posting_mode` and `posting_owner` make comment ownership explicit.
- `reviewer_isolation` carries the shared no-cross-reading rule plus a command-specific
  codename prefix.
- `ci`, `review`, and `fix_loop` record command-specific re-check, reviewer fan-out,
  histogram, degradation, and budget semantics.
- `completion` records whether the command hands off, never merges, posts a summary, or
  applies a completion marker such as `review-cycle-complete`.

Projects can override these values through `policy_pack.workflow_policies` without
changing the packaged command bodies.
- `regression` uses `workflow_profile.profile: "scan-and-file"`. Its shared primitives
  include canonical base scanning, clean-tree preflight, read-only worktrees, area fan-out,
  reviewer isolation, confidence filtering, dedupe, issue locking, issue creation, ship
  handoff, final reports, and operator consent.
- `review-all-day` uses `workflow_profile.profile: "time-window-scan"`. Its shared
  primitives include merge-window spans, remote ref scope, batch/fan-out selection, reviewer
  isolation, diff truncation, finding filtering, dedupe, title-prefix issue creation, final
  reports, and operator consent.

## Adapter rules

Adapters must:

- treat every command step as contractual: complete it, record the requested evidence, or
  mark it `N/A — <reason>` before moving on
- post or write required external side effects through the selected transport, including PR
  bodies, review summaries, jury verdicts, issues, comments, reports, branches, and release
  artifacts
- reject local/chat-only evidence for steps that require public GitHub or file-system output
- read the contract before mutating files or GitHub state
- stop when required capabilities are missing
- report optional capability degradation explicitly
- use `github_transport` instead of duplicating `gh` vs MCP mapping tables
- stop before live mutation when `operator_consent.requires_operator_consent` is true
- pass `operator_consent.delegated_agent_scope` to delegated agents before work starts
- block or escalate if a delegated agent attempts work outside `approved_mutation_scopes`
- never infer secret or credential approval from project knowledge; require the `secrets` scope
- preserve `no_mutations: true` under dry-run
- use `backbone_plan[].extension_slots`, `extension_hooks`, and `gates` from the contract
  rather than reparsing project config or project-local prose

Projects can still declare project-specific policy in config and extensions, but the
contract shape itself stays consumer-neutral.

## Command Step Evidence

Generated command surfaces include a command-step evidence rule so autonomous agents cannot
silently skip lifecycle steps. The rule is intentionally generic: a step is done only when the
agent completed the work, recorded the evidence requested by the command, or explicitly marked
the step not applicable with a reason. Mutating commands must make required side effects
observable through GitHub, git, or the configured report path before moving forward.

For `ship` (in either profile), this means a PR body is not valid when it contains only a closing
reference. It must include Context, Changes Made, Testing, Fix evidence, Docs Impact, and the closing issue
reference. If review or jury ran, the orchestrator must post the final reviewer verdicts and
the single jury summary/verdict to the GitHub PR. A local transcript or chat-only note is not
merge evidence.
