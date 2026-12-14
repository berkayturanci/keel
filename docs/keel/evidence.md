# Evidence Chain & Auditability

> **Keel guarantees verifiable provenance for every merged change.**
> Every PR merged through Keel carries an unbroken, commit-bound record of who reviewed it,
> what was tested, which gates passed, and why it was safe to merge — an auditable trail
> by construction, not bolted on after the fact.

---

## The Enterprise Challenge: Agentic Trust & Auditability

As software engineering teams transition from human-only development to multi-agent automation,
a fundamental governance problem emerges:

1. **How do you prove an AI-generated change was actually reviewed and tested?**
2. **How do you prevent race conditions where a PR is approved, but modified before merging?**
3. **How do compliance, security, and release teams audit autonomous agent operations?**

In enterprise orchestration (e.g. Camunda, SOC 2, ISO 27001), process explainability and audit trails
are mandatory. Keel provides the software engineering equivalent: the **Auditable Evidence Chain**.

---

## Core Primitives of the Evidence Chain

### 1. Commit-SHA Binding (Zero Approval Drift)
In traditional PR workflows, an approval given on commit `A` remains valid even if a subsequent commit `B`
is pushed.

In Keel's evidence gate (`s10 merge`), approvals and review verdicts are strictly bound to the **exact `HEAD_SHA`**:
* A verdict comment is a plaintext block headed by the `keel.review-verdict.v1` marker,
  carrying the head it is pinned to and the vendor and model that produced it:
  ```
  keel.review-verdict.v1
  reviewer: claude-lead
  head: 759b9570e26c9c910f1363896ccf4d8bab762058
  vendor: anthropic
  model: claude-opus-4-8

  Verdict: APPROVE
  Scope reviewed: …
  ```
* **A verdict counts only when it approves (#1426).** The gate reads the first word of the
  comment's first `Verdict:` line, case-insensitively, and counts the verdict toward
  `review-verdict-N` only when that word is `APPROVE`, `LGTM` or `PASS` — what
  `render_review_verdict` (`LGTM`), the jury mapping (`APPROVE`/`READY` → `LGTM`) and the
  host reviewers on keel's own pull requests (`APPROVE`, and earlier `pass`) actually write.
  `APPROVE — minor nits` approves; `REQUEST_CHANGES`, `COMMENT`, `ABSTAIN`, any other word and
  a verdict with no `Verdict:` line do not.
* **A rejection holds the merge, by name.** A reviewer whose verdict at the head does not
  approve is not merely left uncounted — then another reviewer's approval could make up the
  number — but raises a blocking `review-verdict-not-approved` finding, which `keel merge`'s
  refusal names: `review-verdict-not-approved: alice requests changes at <head>.`
* **A reviewer's latest verdict is their review.** Verdicts are ordered by when they were
  posted (`created_at`, or a review's `submitted_at`; an edit does not reorder one), and each
  reviewer is judged by their last one at the head — or at a head the capture exemption below
  carries forward, so a rejection there still holds. A reviewer who requested changes and then
  approved counts; one who approved and then requested changes holds the merge. A rejection
  pinned to an older head is not read: the new head is answered by the reviewer's next verdict.
* **An insubstantial verdict blocks only when it is that latest verdict and it is pinned to
  the current head (#1590).** Grouped by reviewer and ordered by comment time, the latest
  approving verdict that answers for this head counts toward `review-verdict-N` only when
  that verdict itself has substance. Substance includes the pull request title: a verdict
  that only restates a title does not count, on the current head or on a covered ancestor.
  The count, the vendor check, the block and the not-approved findings are one tally, so
  they cannot disagree. It raises a blocking `review-verdict-insubstantial` finding only
  when that latest verdict is also pinned to the current head — a head the capture exemption
  merely carries forward is an earlier head, does not count, and does not block. Replacement
  is decided among the verdicts that answer for this head. A later verdict pinned to some
  other commit does not replace a thin verdict on the current head and does not clear the
  block. An older insubstantial verdict that a newer one answering for this head replaces,
  or one pinned to an earlier head, is a **note** on the report (`notes`), not a finding,
  and never fails the gate. The required count is unchanged: it still takes that many
  substantial approving verdicts on the current head, and the vendor rules are unchanged. `keel review --live` and `keel ship --pr N` run this same check, so
  the operator sees a blocking insubstantial verdict before the CI wait.
* **A jury verdict counts only when its consensus approves (#1429).** A
  `keel.jury-verdict.v1` comment is the panel's consensus record, and the gate reads its
  `AI Jury verdict:` line the way it reads a review's `Verdict:` line: the first word, any case
  (`AI Jury verdict: REQUEST_CHANGES.` reads `REQUEST_CHANGES`), against the same
  `APPROVE` / `LGTM` / `PASS` set. The **latest** trusted jury verdict at the head (or a head the
  capture exemption carries forward), ordered by when it was posted, is the panel's word — a
  re-run that approves supersedes the rejection before it, and the reverse holds. When it does
  not approve — `REQUEST_CHANGES`, `NEEDS_INFO`, `COMMENT`, `ABSTAIN` (what keel writes when
  the panel produced no chair synthesis), `NO_QUORUM`, an unknown word or no line —
  `jury-verdict` is unsatisfied and a blocking `jury-verdict-not-approved` finding names the
  consensus and head: `the jury's consensus at <head> is REQUEST_CHANGES, not an approval.` It
  blocks wherever the jury verdict is required; an advisory or deferred panel's rejection is
  reported as `minor`. One exception is opt-in per project: with
  `knobs.team.jury.comment_consensus` on, a `COMMENT` with no `critical`/`major` item in its
  findings summary, beside at least `min_approvals` approving review verdicts at the head and
  none that fails to approve, satisfies `jury-verdict`, and `keel merge` files its minors as
  one follow-up issue (#1570; [configuration.md](configuration.md#jurycomment_consensus--a-comment-panel-with-nothing-blocking)).
  Until #1429 the line was not read, and on the `keel init` scaffold
  (`gates: [build, lint]`, no `jury` gate) nothing else stood between a rejecting panel and
  `keel merge`. Since #1436 the `jury` gate reads the same consensus, so a gating jury whose
  consensus does not approve also records no gates-pass for the head — and since #1437
  `keel ship` judges that gate from the same standing comment when one is posted for the head,
  rather than convening a second panel whose result nothing ties to it. The panel-shape readers — the `vendors:` / `panelists:` counts and whether a
  panel sat — still read the comment's presence: a panel that rejected the change still sat.
  The panelists' ballots that `keel review --from-jury` posts are review verdicts, and are read
  like any other: a ballot that requests changes holds. A panelist's `COMMENT` — ai-jury's
  stance for one whose worst upheld finding is minor or nit — is posted as `LGTM` with its
  findings listed, the same as a host's `APPROVE — minor nits`; it stays `COMMENT`, and holds,
  if it carries a critical or major finding (#1500). The panel's consensus is not converted:
  a chair's `COMMENT` still fails the jury requirement.
* If the head commit changes by even one byte, previous review evidence is automatically invalidated,
  and Keel halts the merge until the new commit is re-verified by the backbone.
* **One exemption, and only one: the lesson `keel capture-land` lands (#1203).** With an in-repo
  learning sink, `/keel:ship` commits the run's learning onto the pull request after review, which
  moves the head. A verdict or
  gates-pass pinned to head `H` answers for head `H′` only when every commit between them has
  **one parent**, carries the **`keel.capture-land.v1:` marker line**, and **adds or modifies
  exactly one path inside the configured learning sink**. Any other commit invalidates the pins as
  before, and a project without an in-repo sink and capture enabled gets no exemption at all. See
  [`--onto`](cli.md#--onto-the-lesson-rides-the-pull-request).

### 2. Multi-Vendor Agent Attribution
Every agentic mutation (implementation in `s4`, review in `s7`) is permanently stamped with standard attribution:
* `agent:<vendor>` (e.g. `agent:agy`, `agent:anthropic-api`, `agent:ollama`)
* `model:<base>` (e.g. `model:claude-opus-5`, `model:gemini-3`, `model:qwen2.5-coder`)

Attribution is captured both in the git commit metadata, the PR labels, and Keel's durable run ledger.

A missing `agent:<vendor>` label blocks at `evidence-verify` / `keel merge`, and is also caught earlier by `keel review --live` and `keel ship --pr N` (#1504), which print the `gh pr edit` command that fixes it. A missing `model:<base>` label is an advisory (`minor`) `attribution-model-label` finding, not a block.

**The labels come from core, never from prose.** `keel.agents.attribution()` is the only
definition of what a vendor/model pair is labelled, and `keel attribution` is how an
adapter asks for it:

```bash
keel attribution --vendor agy --model gemini-3.8-flash-high --json
# {"agent_label": "agent:agy", "model_label": "model:gemini-3", "system": "agy:gemini-3.8-flash-high"}
```

Re-deriving the labels by hand is the failure this rule exists to prevent. A host that
composed them itself wrote `agent:gemini` / `model:gemini` on the PR **and**
`gemini:gemini-3.8-flash-high` into the ledger; the two agreed with each other, so the
vendor cross-check passed while neither matched Keel's vocabulary. `evidence-verify`
therefore also runs an `attribution-vocabulary` check: it recomputes the expected labels
from the ledger record's `actors.implementer` and refuses (blocking) any `agent:` /
`model:` label the CLI could not have produced, naming the expected labels in the finding.
The check is skipped, never failed, when no ledger record is available. On the writing
side, `keel ship --live --append-ledger` warns when `actors.implementer` names a vendor
that is neither built in nor a configured `knobs.delegate_profiles` entry.

### 3. Gate Arming: Ship Provenance First, Branch Name Last
The gate is fail-closed: an unarmed gate derives no requirements, so it must be armed for
any PR that came out of the backbone. `keel.evidence.gate_decision()` consults these
signals **in order**, and the order is part of the contract:

| # | Reason | Signal |
|---|---|---|
| 1 | `operator-waiver-label` | The `keel:evidence-waived` label — the one sanctioned disarm, checked first so it is never shadowed. |
| 2 | `gate-label` | The legacy `evidence_gate_label` opt-in. |
| 3 | `ship-provenance-comment` | A **trusted** PR comment carrying `keel.ship-provenance.v1`. |
| 4 | `ship-branch` | **Legacy fallback**: a head ref matching `^(feature\|fix\|chore\|docs\|test)/issue-\d+`. |
| 5 | `ship-assessment-comment` | A trusted (or `github-actions`) `keel ship` assessment comment. |
| 6 | `review-verdict-marker` | A trusted comment/review carrying `keel.review-verdict.v1`. |
| 7 | `ship-run-ledger` | A readable `ship_run` ledger record for this PR. |

Nothing was removed when the marker was added — every path that armed the gate before
still arms it. What changed is that the **run stamps itself** instead of being recognised
by the name someone gave its branch. A live run posts the provenance comment as soon as the
PR exists:

```bash
keel post-comment .keel/project.yaml --root . --target pr:<PR> \
  --artifact ship-provenance --body-file <rendered.md> --run-id "$RUN_ID"
```

with the body rendered from `keel ship --json` → `result.artifact_bodies.ship_provenance`
(see [artifacts.md](artifacts.md)). Signals 4–7 all depend on something outside the run's
control — a branch-naming convention, a CI comment, a posted verdict, a ledger file that
may live in a per-run worktree the verifier cannot read. A ship run that named its branch
`fix/2467-slug`, whose verdicts were never posted, and whose ledger was out of reach read
as `enforced: false (no-ship-provenance)`: the gate that exists to require review disarmed
itself exactly when review had not happened. The marker closes that hole.

Only a **trusted** comment arms the gate — the same fail-closed `author_association` rule
every other evidence source uses — so an outside contributor cannot manufacture provenance.

### 4. Who the Reviewers Are: the Bench, or the Panel

The required `review-verdict` count comes from the review contract's `reviewers` block, and
`knobs.team` decides what that block describes (see
[configuration.md](configuration.md#team)):

| `reviewers.panel` | `reviewers.source` | What must be posted |
|---|---|---|
| `reviewers` | `team.review.by_tier.<n>` / `risk-tier` / `override` | One verdict per staffed host seat. |
| `jury` | `jury` | One verdict per **ai-jury panelist ballot**, plus the `jury-verdict` consensus record. |

The bench is a pure function of **config + tier + role + `--reviewers` / `--review-delegate`**,
and of nothing else — not a jury flag, and not the measured participating-vendor count. It
has to be: the six commands that resolve this contract are not *given* those inputs
uniformly (all six accept the jury flags since #1043, but keel's CI passes `--no-jury` to
`evidence-verify` on every run and to `ship`/`plan` on none; only `evidence-verify` and
`keel merge` can read a posted vendor count), so a bench that moved with either would have
one surface requiring the panel's ballots while another demanded a host bench of the same
pull request.

On a `review.by_tier.<n>: jury` tier the panel *is* the review: `s7` dispatches ai-jury once
and `keel review --from-jury <report.json>` maps each ballot that counts as a review onto a
head-pinned `keel.review-verdict.v1` carrying the vendor and model that produced it
(ai-jury `is_review`: panelist, substantive scope, not `ABSTAIN`). Running host
reviewers **and** the panel over the same diff is what this replaced — it paid twice for the
same reading while the panel's per-reviewer ballots reached no gate at all.

**How the requirement is sized.** The panel decides how many reviews there are — abstentions
do not count — so the
posted `keel.jury-verdict.v1` declares `panelists: <N>` beside `vendors: <N>`, and
`evidence.jury_panel_size()` reads it back — the same channel, and for the same reason: the
run ledger and the jury artifact live under the gitignored `.keel/state/`, so a hosted
runner can read neither, while PR comments are always visible.

`min_vendors` is a **floor, not a fallback**: the required count is
`max(declared, min_vendors)`, so a declared count can only ever *raise* it. Before any
verdict declares one, the floor stands on its own — an unmeasured panel cannot satisfy the
gate by being unmeasured — and a verdict declaring fewer ballots than the floor does not
lower it either. That asymmetry is deliberate: the count is read off a PR comment, and the
one shape that means "the panel came back short" must not be the shape that relaxes the
gate.

It also means the surfaces size the requirement differently, convergently and on purpose.
`keel plan`, `keel ship` and `keel step-verify` resolve the contract with no pull request in
reach, so on a panel tier they publish the floor; `keel review`, `keel evidence-verify` and
`keel merge` read the posted verdict and require the panel that actually sat. Because the
count only rises, a planning surface can understate what will be required but never
overstate it, and no two surfaces that can both see the panel disagree.

**Vendor distinctness asks a panel the panel's own question.**
`evidence_require_distinct_vendors` is **opt-in and off unless the project sets it** — unset
is `false` on every risk tier (#1065), because the independence claim it enforces is one a
project makes, not one keel makes for it. Where a project *has* set it, it normally wants one
distinct vendor per required verdict, which is the right question for a bench keel staffs. For
a panel, keel did not pick the seats: every ballot must still declare a vendor, but the panel
as a whole must span at least `jury.min_vendors` distinct ones. Three ballots from two vendors
is a legitimate cross-vendor review; three from one vendor is one opinion three times and
fails with `review-vendor-distinctness`.

**A panel tier never downgrades.** Where the jury sits *beside* a host bench, a panel with
fewer than `jury.min_vendors` participating vendors is downgraded `gating → advisory` and
its verdict stops being required (see
[cli.md](cli.md#--jury-vendors-n--the-panel-decides-whether-the-jury-gates)) — sound there,
because the bench still reviewed the change. Where the panel **is** the review there is no
bench behind it, so the downgrade is suppressed: the ballots stay required, the jury verdict
stays required, and `jury.downgraded` reports `false`. A short panel does not get to excuse
itself from the consensus record that says it was short; the shortfall is what the vendor
check above reports. The requirement shrinks in no direction at all, which is what a moving
bench could never have promised.

### 5. Phase-Separated Verification Contract
Evidence requirements are split by lifecycle phase:
* **Pre-Merge Phase (`s10`)**: Requires verified `review-verdict` (from required risk-tier reviewer count),
  a `jury-verdict` whose consensus approves whenever the resolved jury mode is `gating` (a tier-3 change
  by default, unless the run passes `--no-jury`, and whether or not the `jury` binary is installed —
  a posted verdict that rejects holds the merge by name, #1429), and passing gate results
  (`build`, `lint`, and `jury` or `revert-check` when `gates:` lists them).
* **Post-Merge Phase (`s11`)**: Records `closure-comment` and `compound-learning` markers.

The pre-merge gate strictly validates what exists before the merge, preventing cyclical dependencies
while guaranteeing full review compliance. The two halves of that phase are checked by different
commands: `keel evidence-verify --phase pre-merge` checks the verdicts and nothing else — it reads no
gate result — and the gate results are checked by `keel merge` itself, whose gates-SHA step refuses a
head with no gates-pass record in the run ledger (`--hotfix` skips that one step).

### 6. Transparent Deferrals & Audit Trail
In real engineering teams, legitimate exceptions occur (e.g. emergency hotfixes outside the merge window,
or temporary gate waivers).

Rather than offering an unmonitored backdoor, Keel makes exceptions **first-class and auditable**:
* **`--deferral` / `keel:evidence-waived`**: An operator can explicitly waive specific requirements.
* **Audit Record**: the waiver is visible where it was made, and nowhere else by itself.
  `keel evidence-verify` takes no `--operator` and writes nothing — no ledger entry, no comment; it
  reports a `--deferral` as `(deferred)` and a waiver label as the rule that disarmed the gate. The
  durable record is the one the operator leaves: the label on the PR, and a deferral recorded in the
  PR/issue conversation before branch protection is bypassed
  ([command-contracts.md](command-contracts.md)).

### 7. Header-Anchored Marker Classification
What a comment *is* — a review verdict, a jury verdict, a closure comment, a ship-provenance stamp,
a deferral — is decided by its **header line** and nothing else: the first non-empty line, which every
Keel renderer emits as the marker alone, either bare (`keel.review-verdict.v1`) or wrapped in an HTML
comment so it renders invisibly (`<!-- keel.closure-comment.v1 -->`). A marker further down the body is
prose, not a classification signal — a reviewer writing "I checked the `keel.jury-verdict.v1` handling"
is quoting a string, not filing a jury verdict. Testing for the marker anywhere in the body could not
tell the two apart: two `keel.review-verdict.v1` comments whose scope mentioned the literal string
`keel.jury-verdict.v1` were counted as `jury_verdict: 2, review_verdict: 0`, and the review that
actually happened was invisible to the gate (#1026). This is the same anchoring the `reviewer:` /
`head:` / `vendor:` header fields already use (#868), extended from the fields to the marker itself.
A header naming **two different markers** does not say which artifact it is: that comment is excluded
from every count and reported as an advisory `malformed-evidence-comment` finding (`minor` — it never
blocks on its own), rather than being counted for both or silently dropped.

The **ship-assessment comment** is anchored the same way (#1035). Its heading, `### 🚢 keel ship`, is a
Markdown heading rather than a versioned `keel.*.v1` marker, so it cannot join the marker set — but it is read as
an *exclusion* by both verdict classifiers, and as a whole-body test it let a reviewer disarm their own verdict by
quoting the heading while describing what they reviewed ("the `### 🚢 keel ship` comment claims the gates
passed, but…"). The verdict was then uncounted and `evidence-verify` reported `missing: review-verdict-N` for a
comment sitting right there on the pull request. A comment is now an assessment only when its header line **leads
with** that heading or with the CLI's own `keel ship —` banner. Both forms are what a real assessment starts
with — the workflow writes the heading first, a raw paste of the summary leads with the banner — so the
`ship-assessment-comment` arming signal and the two exclusions keep sharing one test and nothing that armed the
gate through a genuine assessment stops arming it.

The wrapper is matched **literally, never with a regex**. Keel does not parse HTML — it recognises the
one wrapper `closure.render_closure_comment` writes and refuses everything else. A pattern that treats
`-->` as *the* comment terminator is wrong about HTML, because a browser also ends a comment at `--!>`,
and a classifier that disagrees with the renderer about where a comment ends would let a body render
invisibly on the page while still counting as evidence. So `<!-- keel.review-verdict.v1 --!>`, an
unterminated `<!--`, two wrappers on one line, or anything trailing the close is left intact and
therefore does not classify. The cost is that a hand-rolled wrapper loses its classification; the
alternative is guessing, which is the failure mode.

---

## Offline Verification: `keel evidence-verify`

Compliance auditors and CI pipelines can independently verify the evidence chain against the
repository policy. With `--pr` the verifier fetches that pull request's verdict comments and
reviews from GitHub; supply them as files instead (`--pr-comments-json`, `--pr-reviews-json`,
`--pr-body-file`) for a check that makes no network calls of its own.

```bash
# Verify a PR's evidence chain against the repository policy (fetches the verdicts from GitHub)
keel evidence-verify .keel/project.yaml --root . --pr 554 --head-sha cfe06ca8...
```

The verifier confirms:
1. Presence of required reviewer verdicts matching the risk tier (`TIER-1` = 1, `TIER-2` = 2, `TIER-3` = 3),
   counting only reviewers whose latest `Verdict:` line approves — and no reviewer whose latest
   verdict at the head requests changes (or otherwise does not approve).
2. Exact matching between the verdict `head_sha` and the target commit.
3. Proper agent attribution.

It does **not** read gate results: whether the gates passed on this head is `keel merge`'s gates-SHA
check, not this command's.

### Three-State Verification Lifecycle

To provide honest optics during in-flight pull requests while strictly preserving fail-closed merge security, `keel evidence-verify` distinguishes between missing evidence and invalid evidence:

| Status | CLI Exit | GitHub Check-Run | Meaning | Merge Allowed? |
|---|---|---|---|---|
| **`waiting`** | `2` | *incomplete* (🟡 yellow dot) | Required evidence for the active phase is not posted yet, or a verdict is pinned to a commit that is not the head. | ❌ Blocked |
| **`pass`** | `0` | `success` (✅ green check) | All required evidence items for the active phase are verified and match `HEAD_SHA`. | ✅ Allowed |
| **`fail`** | `1` | `failure` (❌ red mark) | Explicit violations detected: a review verdict at the head that does not approve (`review-verdict-not-approved`), closure comment mismatch with the ledger record, a missing attribution label, an attribution label outside Keel's vocabulary (`attribution-vocabulary`), or an unarmed gate. | ❌ Blocked |

The `keel-ship` workflow publishes these as a real check-run named
**`keel evidence (required)`**, against the PR head, on every run. That check —
not the workflow job's own exit code — is the one to put in branch protection.
The job that runs the verification is deliberately named something else
(`keel evidence (verify)`), because Actions names a job's own check after the
job and that check can only ever report "the job ran": two same-named checks on
one commit would be indistinguishable to branch protection, which matches by
name.

Two decisions are worth stating outright, because both are easy to get wrong:

* **The waiting state is published as an *incomplete* check, not as a
  conclusion.** GitHub's branch protection accepts three conclusions as
  satisfying a required check: *"Required status checks must have a
  `successful`, `skipped`, or `neutral` status before collaborators can make
  changes to a protected branch."* So concluding the waiting state as `neutral`
  — the obvious reading of "grey, not red" — would let a merge through with no
  evidence at all. An incomplete run blocks the merge and still renders as a
  yellow dot rather than a red X, which is the signal actually wanted. It
  completes to `success` or `failure` once the evidence resolves.
* **Being unable to report is not a pass.** If the check-run cannot be
  published the step fails rather than exiting 0, in every state including the
  passing one — with one deliberate exception, below, for pull requests from a
  fork, where publishing is impossible rather than broken.

Two consequences of how GitHub's check-runs API works, both load-bearing:

* **The check is upserted, not re-created.** `POST /check-runs` has no upsert on
  (name, head SHA), so publishing blindly would leave one check per run stacked
  under the gating name — at least one of them permanently incomplete. Branch
  protection matches by name, which is the same ambiguity the separate job name
  avoids. The workflow looks the check up first (`--method GET`; `-f` alone
  switches `gh` to POST, which 404s) and `PATCH`es it when it exists.
* **A fork PR cannot publish at all.** Its token is read-only whatever
  `permissions:` declares. Failing the step unconditionally there would leave
  every fork contribution red with no route forward, including one whose
  evidence verified — so on a fork the job's own exit code carries the verdict
  instead: green only for a real pass, red while waiting or on a violation.

  Recovery is **Run workflow** (`workflow_dispatch`) from the base repository
  with the pull request's number — not "Re-run all jobs", which replays the same
  read-only token. Expect it to come back red once: a fork PR carries no
  ship-provenance comment, does not match the legacy ship-branch pattern, and has
  no assessment comment or ledger, so the
  gate is unarmed and refuses to report success for a check that verified
  nothing. Generate real provenance by running the ship adapter against the pull
  request, or apply the operator waiver label. See
  [github-actions.md](github-actions.md) for the full path, and do not make this
  check *required* until you have it.

The workflow re-runs on `issue_comment` as well as on pushes, because that is
what a verdict *is*: `keel post-comment` calls `POST /issues/{n}/comments`.
Without it, posting a verdict fires no event, so the incomplete check on that
SHA would never be revisited — and the only self-service retrigger, a new
commit, changes the head SHA and invalidates the very verdicts that would have
let it pass. Subscribing to `pull_request_review` instead reads tidier and fires
never: across the last twelve merged pull requests here, all 33 verdict markers
were issue comments and none were reviews.

`keel finish` does not wait for that `issue_comment` run. Its CI step stops on a red
check at the poll that sees it, and a verdict comment does not always start a new run
before then — measured on a pull request whose evidence checks had already failed on the
push, with no later run from the verdict comments. When `keel evidence (verify)` or
`keel evidence (required)` completed before the newest verdict comment, finish
re-requests that failed Actions run once itself and waits. A run that completed after
the verdict is a real failure and is not retried. Listening for `issue_comment` stays
as it is: the job runs from the default branch, does not check out the pull request
head, and skips closed pull requests and plain issues, so the trigger is safe and is
not the bug.

Only a comment on an **open** pull request counts. A closed one cannot merge, so
the gate has nothing to re-evaluate and — with no verdicts to find — could only
fail; and since a comment run is attributed to the default branch's head, that
failure used to land on `main`'s latest commit every time a bot closed its own
pull request with a comment.

"Open" is decided twice, because the obvious place to look is wrong for the case
that matters. The job's `if:` reads `github.event.issue.state`, which stops a reply
to an already-closed pull request before a runner starts. But the payload holds the
state at the moment the comment was *written*, and Dependabot writes "…is up-to-date
now" two to five seconds before it closes (`gh pr close --comment` orders things the
same way) — so for exactly those comments the payload says `open`. The job's first
step therefore asks the API again, and the rest of the job stands down on `CLOSED`
or `MERGED`. Anything it cannot read — an API error, an empty answer — runs the gate
as before, and a job that stands down publishes nothing, so it can never turn the
required check green. Reopening a pull request fires `pull_request` with `reopened`,
which re-evaluates it, so nothing is skipped that could still merge.

One consequence worth knowing before you try to verify this: like `schedule`,
`issue_comment` always runs the workflow file from the **default branch**, never
the pull request's copy. (`workflow_dispatch` is not in that group — it runs the
file from whichever ref you dispatch.) So a change to this
trigger cannot be exercised on the pull request that makes it — it starts working
once merged. The same rule is why the path is safe: the comment event never checks
out contributor-authored code, even though it holds `checks: write`.

---

## Complete Enforcement: How to Prevent Agent Bypasses

Keel enforces the evidence chain programmatically, but complete end-to-end enforcement requires pairing Keel's deterministic core with standard repository protections:

### 1. Keel Core Deterministic Enforcement
* **Fail-Closed Evidence Gate**: `keel merge` blocks if required reviewer verdicts are missing or not pinned to the head commit SHA, if a reviewer's verdict at that head does not approve, or if no gates-pass record matches that SHA. `--hotfix` is the one audited bypass, and it skips only the gates-SHA check and the merge window; the evidence, CI, lock and checkpoint-gate checks still apply.
* **Independent Diff Verification**: The orchestrator inspects actual git filesystem diffs rather than trusting agent-declared file lists.
* **Merge Lock & Window**: Simultaneous agent merges and out-of-window merges are blocked at the filesystem and clock level.

### 2. GitHub Repository Protection (Recommended Setup)
To prevent autonomous agents from bypassing the Keel backbone via direct `git push origin main`:
* **Require Pull Requests**: Disable direct pushes to the default branch (`main` / `develop`).
* **Require Status Checks**: Require the `keel-ship` / CI workflow checks to pass before merging.
* **Restrict Bypass Permissions**: Only designated human administrators may bypass rulesets.

### 3. No Bot Exemption — A Decision, Not An Omission

The gate has one requirement for every pull request: the reviewer verdicts its risk tier requires
(one, two or three), bound to the head SHA, plus an `agent:<vendor>` label. It exempts no account, and
[#1023](https://github.com/berkayturanci/keel/issues/1023) — which asked for a narrow exemption
so one machine-generated release pull request could merge itself — was answered by removing the
pull request instead.

Three reasons the exemption was refused, in order of weight:

1. **The author is not a reliable key.** Several bots commit through the GitHub API *as the
   repository owner*, so their commits carry a human login; an identity check sees a human.
   Measured in the sibling repository on 2026-09-03
   ([ai-jury#676](https://github.com/berkayturanci/ai-jury/issues/676),
   [#680](https://github.com/berkayturanci/ai-jury/pull/680)), where a bot pushed on top of a
   reviewed head from a stale checkout and silently reverted two merged pull requests — 25
   files, 2,491 deletions. An exemption is precisely the mechanism that would let a change of
   that shape past review.
2. **A content filter is not a gate.** "One file, only these two lines" describes the diff at
   the moment it is evaluated. A later push changes the diff; an exemption that re-evaluates is
   a race, and one that does not is a signature over the wrong bytes.
3. **The asymmetry with the PR-description lint is real.** That lint exempts bots by GitHub's
   account classification (#963) and can afford to — its worst outcome is a badly-described
   pull request. This gate's worst outcome is an unreviewed change on `main`.

The general form: when a gate blocks the only sequence able to satisfy it, fix the sequence.
An exemption records that the requirement was unsatisfiable and keeps it anyway. See
[The Homebrew release chain](homebrew-release-chain.md) for the case that made this concrete.

---

## Comparison: Opaque Agents vs. Keel Evidence Chain

| Dimension | Standard Coding Agents | Keel Evidence Chain |
|---|---|---|
| **Approval Validity** | Stale approvals persist across new commits | Strictly locked to commit `HEAD_SHA` |
| **Review Integrity** | Unchecked self-reviews or single model | Tier-based multi-agent / cross-vendor panels |
| **Audit Trail** | Ephemeral chat logs | Durable commit markers + JSON ledger records |
| **Exception Handling** | Undocumented force-pushes | Audited, operator-attributed deferral records |
| **Compliance Readiness** | Manual auditing required | Automated offline verification (`evidence-verify`) |
