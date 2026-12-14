# `project.yaml` reference

A keel consumer holds exactly one `project.yaml` (plus its `.keel/extensions/`).
It is validated against the bundled JSON Schema (`src/keel/schema/project.schema.json`)
by `keel validate`. Unknown keys are rejected, so typos fail loudly.

## How to read this reference

Each field below is validated by the bundled schema. Unknown keys are rejected. Paths and
commands are project-owned values; Keel core reads them to plan, validate, classify, or
preflight work, but project-specific behavior stays in config, extension files, or
project-provided commands.

Required fields are required by schema validation. Optional fields may still be required by
a specific command or extension policy at runtime; those runtime requirements should be
declared through `required_capabilities`, `policy_pack`, or extension docs.

## Top-level fields

| field | type | required | description |
|---|---|---|---|
| `extends` | `"keel"` (const) | ✅ | marks the file as a keel consumer config |
| `core_version` | string | ✅ | pinned keel core range, e.g. `^1.0` |
| `base_branch` | string | ✅ | branch PRs target (`develop`, `main`, …) |
| `knobs` | object | ✅ | per-project values (see below) |
| `owner` | string | | GitHub owner |
| `repo` | string | | GitHub repo |
| `platform` | string | | free-form tag for the consumer's runtime family |
| `timezone` | string | | IANA tz for the merge window (`Europe/Istanbul`, `Etc/GMT-3`); required with `merge_window` |
| `merge_window` | string `HH:MM-HH:MM` | | open merge window (hours `00`-`23`, the two ends must differ); the complement is the night no-merge window; required with `timezone` |
| `merge_window_mode` | `freeze` \| `pause` | `freeze` | outside the window: `freeze` blocks the merge but keeps gates/CI running; `pause` halts the pipeline |
| `consent_mode` | `explicit` \| `standing` \| `agent` | `explicit` | default live-run consent mode for every command |
| `gates` | string[] | | built-in gates to run: any of `build`, `lint`, `jury`, `revert-check` (off unless listed, see [`knobs.revert_check`](#revert_check)); a run that plans no gate at all blocks (see below) |
| `extensions` | object | | add-only Lego pieces keyed by named slot |
| `extensions_dir` | string | | dir holding extension files (default `.keel/extensions`) |
| `policy_pack` | object | | durable project-owned policy data (see below) |

### Top-level field details

#### `extends`

Must be `keel`. This is the schema marker that tells tools the file consumes the Keel
backbone.

#### `core_version`

The selected Keel core version range for this consumer, for example `^1.0`. Humans and
adapters use it to keep installed command surfaces aligned with the expected core contract.

#### `owner` and `repo`

Optional GitHub repository coordinates. Commands that read or write GitHub state use these
when present; otherwise they may infer the repository from the local git remote or the
selected GitHub transport.

#### `base_branch`

The branch that implementation work is forked from and PRs target. Ship, wrap, regression,
review-all-day, and CI assessment all use it when computing diffs or deciding whether a
branch is in scope. `ship`, `review`, `finish`, `merge`, `capture-land`, `evidence-verify`,
and `run-gates` (when it is given a pull request) replace it for that run with the pull
request's own base (`gh pr view --json baseRefName --repo <owner>/<repo>`) when the lookup
returns a non-empty name, and keep this value when there is no pull request or the lookup
fails or is empty (#1585). A failed lookup falls back without a warning; the `(base …)`
line shows which branch was used. The base must exist locally as `origin/<base>` or
`<base>`: keel does not fetch it, and an unreadable diff is classified at the strictest tier.

#### `platform`

A free-form consumer runtime tag. It is informational and useful in generated plans,
reports, and docs; it must stay generic enough that core behavior does not branch on a
specific product.

#### `timezone` and `merge_window`

`timezone` is an IANA timezone used to evaluate `merge_window`. `merge_window` is the open
merge interval in `HH:MM-HH:MM` format and may wrap midnight. `keel window` and `keel ship`
use both values to decide whether a merge may proceed.

The two are **all-or-nothing**: set both, or neither. A config that sets exactly one is a
`ConfigError`, because the half-configured pair cannot be evaluated — every surface reads
a missing half as "no window configured" and reports the window *open*, so a project that
declared `merge_window` and forgot `timezone` used to merge straight through the night it
meant to block.

Both values are also checked for meaning, not just shape, at `keel validate` time:
`merge_window` must parse as `HH:MM-HH:MM` with hours `00`-`23` and minutes `00`-`59`
(`29:00-01:00` is rejected), and `timezone` must resolve as an IANA zone on this machine
(`Definitely/Nowhere` is rejected). Both used to be accepted and then raised out of the
middle of a `keel ship` run instead.

A window's two ends must also **differ**. `09:00-09:00` is a `ConfigError`: the window is
evaluated as `opens <= now < closes`, which is empty when the two are equal, so such a
window is closed at every instant of every day — `keel validate` printed `OK` and every
`keel ship` then deferred at the merge gate for ever, which is the same silent-and-permanent
failure as the missing half above. Only the degenerate equal case is refused; a window may
still **wrap midnight** (`22:00-06:00` is the all-night window it reads as), and the
neighbouring minute (`09:00-09:01`) is a real, if narrow, window.

`keel init --wizard` therefore asks for the pair as [one question](cli.md#init-wizard),
never two: it cannot scaffold half of it.

#### `merge_window_mode`

Controls behavior outside the merge window:

- `freeze` keeps non-merge work moving but blocks the merge decision.
- `pause` halts the pipeline outside the window.

If omitted, Keel defaults to `freeze`.

#### `consent_mode`

Default operator-consent mode for live command preflight. The built-in default is
`explicit`, and per-run inputs override it in this order:

1. `--consent-mode explicit|standing|agent`
2. `KEEL_CONSENT_MODE`
3. `consent_mode` in `.keel/project.yaml`
4. built-in `explicit`

Modes:

- `explicit` requires the current run to pass `--approve-scope` for any live mutation
  scopes.
- `standing` allows trusted unattended approval from `KEEL_APPROVE_SCOPE` or
  `automation.approved_scopes`, with an operator identity.
- `agent` delegates prompting/enforcement to the host agent permission model. Keel still
  emits the structured consent contract and delegated scope, but it does not double-prompt
  or fail the preflight for missing `--approve-scope`.

No mode bypasses findings, CI, project gates, merge windows, merge locks, or release
policy. Read-only live contracts do not consume standing approvals, so stale or invalid
standing approval environment values do not break read-only checks.

#### `gates`

Lists built-in gates that should run in the test stage. Current built-in gates are
`build`, `lint`, `jury` and `revert-check`. The last runs only when listed: it re-runs your
tests once per production change on the branch (see [`knobs.revert_check`](#revert_check)).
Unknown gate names are rejected by command execution rather
than treated as project-specific code. Project-specific gates should be declared as
extensions or `policy_pack.test_groups`.

**A run with nothing to judge blocks** (#1364). `gates: []`, a missing `gates:` key (which
loads the same), or a list that plans nothing — `lint` with no `knobs.lint_cmd` — with no
extension or policy-pack preset adding a gate, plans zero gates. That used to print nothing,
exit 0 and let a dry `keel ship` say MERGE, while `keel merge` refused the empty record.
Every gate run now reports an extra outcome named `gates`, failed, with the `major` finding
`no gate configured: gates: in .keel/project.yaml plans nothing to run …` — whatever the
`--phases` scope, because no scope holds a gate — and `--gate-result` cannot clear it. The
test is on the plan, not the key: `gates: []` beside a `tester` extension still runs that
extension and is not blocked. The `tdd-order` gate alone does not count, since it reads the
other gates' verdict and there are none — and it reads the failed `gates` outcome as one of
them, so it fails beside it rather than certifying a test-first history. The schema does not refuse `gates: []`: leaving
the key out is the same config, and project gates may legitimately come from extensions.

Listing `jury` here adds the ai-jury run to `keel run-gates` at s8. It is **not** what turns
the jury on for a run, and leaving it out does not keep the jury off: `ship.resolve_jury`
turns the jury on automatically for every **tier-3** change (one matching `knobs.tier3_globs`), and
the evidence gate then requires a `jury-verdict`. Below tier 3 the jury is off unless a run
passes `--jury` or [`team`](#team) makes the panel a tier's review. `--no-jury` turns it off
below a panel tier, and so does a panel that `team.jury.on_unavailable` found unstaffable.
Without the `jury` binary the s8 run is a no-op (reported `SKIPPED`; with no other gate planned it blocks), but a tier-3 merge still requires a
`jury-verdict` unless the run passes `--no-jury`: only a panel tier's jury is probed for
([`jury.on_unavailable`](#juryon_unavailable--when-the-panel-cannot-be-staffed-here)). It
relaxes to advisory beside a host bench only when a posted verdict (or `--jury-vendors`)
reports fewer than `team.jury.min_vendors` distinct vendors (at least 2).

#### `extensions`

Maps a named backbone hook to a list of extension file names under `extensions_dir`.
Extensions are add-only: they can add project gates, prompts, reports, or checks at the
hook, but they must not reorder the backbone.

#### `extensions_dir`

Directory used to resolve extension file names. The default convention is
`.keel/extensions`.

#### `policy_pack`

Durable project-owned policy data. Keel can validate, plan, and expose it in command
contracts, but executable project behavior remains in extension files or project commands.

## `knobs`

| knob | type | required | description |
|---|---|---|---|
| `build_gate_cmd` | string | | command the `build` gate runs; unset, the gate blocks every run (see below) |
| `lint_cmd` | string | | command the `lint` gate runs (gate skipped if absent, empty or blank) |
| `implementer_agents` | map role→agent | | **deprecated** by `team.implement.by_role`: role to local agent mapping (still accepted and mapped onto it) |
| `team.lead` | seat | | seat that coordinates a batch of ships; workers report through it |
| `team.by_difficulty` | map band→bench | | `easy`/`standard`/`hard` → the bench that staffs work of that weight |
| `team.profiles` | map name→bench | | operator-selectable benches, chosen with `--team <name>` |
| `team` | object | | who implements / gates / reviews per role and risk tier, and how the jury gates |
| `delegate_profiles` | map name→profile | | named generic delegate vendors, referenced as `--delegate <name>` |
| `tier3_globs` | string[] | | high-risk paths that force full scrutiny |
| `ci_workflows` | map name→glob | | CI workflow display name → gating path glob |
| `docs_gate_paths` | string[] | | the docs surface: paths that trigger the docs gate |
| `docs_only_allowlist` | string[] | | paths that may ride along in a docs change without forcing code-risk classification |
| `sot_doc` | string | | source-of-truth doc, e.g. `AGENTS.md` |
| `required_capabilities` | string[] | | runtime capabilities that must be present before mutating work starts |
| `optional_capabilities` | string[] | | runtime capabilities that may degrade explicitly when unavailable |
| `evidence_gate_label` | string | | Legacy PR label that also arms the required pre-merge evidence gate (default `keel:ship`); ship provenance now arms the gate by default |
| `evidence_require_distinct_vendors` | boolean | `false` | requires each required review verdict to carry vendor provenance, and no two to share a vendor. **Opt-in: unset is `false` on every risk tier**; set it to `true` on a project whose reviewer bench really spans vendors |
| `swarm_review_evidence` | boolean | | **Deprecated.** Default `true`. No effect since #1287: swarm landings are `keel merge`, whose evidence gate has no opt-out; `false` is announced as ignored |
| `implement_mode` | `default` \| `tdd` | | the s4 implement profile: one pass (default), or test-first in two phases with the blocking `tdd-order` gate at s8 |
| `loop` | object | | the s4 iteration loop: after each implement iteration the command gates run; green ends the loop, red starts the next with the same brief plus the gate output, up to `max_iterations` (1–10, default `3`). The gate run is the judge, never the implementer's text; composes with `implement_mode: tdd` (wraps phase B) |
| `gate_timeout_s` | integer ≥ 1 | | wall-clock seconds a command gate may run before it is killed (default `600`) |
| `jury_timeout_s` | integer ≥ 1 | | wall-clock seconds the `jury` built-in may run before it is killed (default `600`) |
| `revert_check` | object | | settings for the opt-in `revert-check` gate: the test command (`cmd`, default `build_gate_cmd`), which files are production (`paths`), the unit (`hunk`/`file`), and its cost bounds (`max_changes`, default `10`; `budget_s`, default `1800`) |

### `knobs` field details

#### `build_gate_cmd`

Command run by the built-in `build` gate — the minimum deterministic project health check.

It may be left out, and only means "not chosen yet": `keel init` / `keel setup` leave it
out for a project where they find no test command (no stack detected and no Makefile
`test` rule) rather than write a `make test` that cannot run (#1328). The `build` gate is
still planned while it is unset — `keel plan` marks it `(not configured: set
knobs.build_gate_cmd)` — and every gate run **blocks** on it with the finding `no build
gate configured: set knobs.build_gate_cmd …`. An unset gate is never a pass; it is a
failure that names the key to set. An empty string is still refused by `keel validate`,
and so is a blank one (`" "`, #1364): `sh -c ' '` exits 0 having run nothing, so it used to
report `ok build`. A command gate whose command is blank fails exactly as an unset one does,
whichever runner executes it.

#### `lint_cmd`

Command run by the built-in `lint` gate. If absent, empty or blank (whitespace only), the lint
gate is skipped: a blank command is not a command, so `lint_cmd: " "` means the same as
leaving it out rather than planning a gate that could only fail.

#### `implementer_agents`

**Deprecated by [`team.implement.by_role`](#team).** Map from a role label or project role
to the local implementer agent name. Still accepted: keel maps each value onto a
`team.implement.by_role` seat, reading a value that names a provider keel can resolve as
that provider and anything else as a host subagent (`subagent:<name>`). That ambiguity —
the same field documented as a vendor string here and as a Claude subagent name in
`ship.md` s4 — is why `team` exists. `team.implement` wins where both name a role.

#### `team`

Who runs the ship. `knobs.team` is the whole team a project fields, not just an
implementer: which provider implements (per issue role), which one gives the mandatory
**gate review**, which ones review (per risk tier — or `jury`, when the cross-vendor panel
*is* the review), who applies the findings, and how the jury gates.

```yaml
knobs:
  team:
    implement:
      default: { provider: claude }
      by_role:
        core: { provider: agy, model: gemini-3.8-flash-high, effort: high }
        docs: { provider: "subagent:docs-writer" }
    gate:                                  # one second opinion on every implementation
      provider: codex
      distinct_from: implementer
    review:
      by_tier:
        "1": [{ provider: claude }]
        "2": [{ provider: claude }, { provider: "subagent:grok" }]
        "3": jury                          # the panel is the review (see the caveat below)
    jury:
      mode: gating
      min_vendors: 2
      on_unavailable: fallback       # or `block` — what to do when the panel cannot sit
    fix: { provider: implementer }         # who applies review findings
    lead: { provider: claude }             # coordinates a batch; workers report through it
    by_difficulty:                         # how much work it is -> which bench staffs it
      easy: { implement: { provider: ollama, model: qwen2.5-coder } }
      hard:
        lead: { provider: claude, model: opus }
        implement: { provider: anthropic-api, model: claude-opus-5, effort: high }
        review: jury
    profiles:                              # operator-selectable benches (--team <name>)
      night-shift:
        implement: { provider: anthropic-api, model: claude-opus-5, effort: medium }
        review: [{ provider: agy, model: gemini-3.8-pro }]
```

**`review.default` and `review.by_tier`.** `by_tier` names the seats for a specific risk
tier; `default` covers every tier `by_tier` does not name, and takes the same two shapes —
a list of reviewer seats, or `jury`. A tier with neither falls back to the tier-derived
count staffed by the host agent, which is keel's pre-`team` behaviour.

**The gate review is adapter-enforced.** `team.gate` is emitted in the assignment and the
adapter dispatches it; core has no evidence item for it, so nothing in `keel merge` or
`keel evidence-verify` blocks a merge whose gate review never ran. This is the same
emit-only boundary operator consent sits behind (see
[`operator-consent.md`](operator-consent.md)) — the deterministic core does not perform the
dispatch, so it cannot certify it happened.

**`fix` is who applies review findings**, and its default is the alias `implementer`: the
seat s4 actually dispatched, whatever it resolved to. Omitting the block means the same
thing as writing `fix: { provider: implementer }`; name a provider instead to send every
fix round to one seat regardless of who implemented.

s9 does not read this key directly — `keel fixloop brief` does, and escalates from it when
a round fails or the seat is unavailable, along the ladder `fix` → `gate` → the host agent.
A rung repeating an earlier one is dropped rather than dispatched twice, and the
three-round review-fix budget is unaffected: the ladder decides who fixes, not how often.
See [`cli.md`](cli.md) under `keel fixloop brief`.

**Providers.** A `provider` names a built-in vendor (`claude`, `codex`, `agy`, `ollama`,
`anthropic-api`, `openai-api`, `google-api`) or a [`delegate_profiles`](#delegate_profiles)
entry. It never names a machine-level `~/.keel/providers.yaml` entry: `keel delegate run`
and the per-run `--delegate` / `--review-delegate` flags resolve through that registry, but
`keel validate` refuses one in the committed `knobs.team` (`unknown provider …`), for the
reason *A committed policy may only name built-ins* gives below. Two spellings are
reserved:

- `subagent:<name>` — a **host (Claude-class) subagent**, never a `keel delegate run`
  dispatch. This is the pre-`team` meaning of an `implementer_agents` value, made explicit.
- `implementer` — *whoever implemented this change*. Valid at `fix.provider` and
  `gate.distinct_from` only.

**Validation** (`keel validate`) rejects a provider name that is neither a built-in vendor
nor a `delegate_profiles` entry nor a `subagent:` name; an `effort` on a provider that has
no spelling for reasoning effort (`claude`, `ollama`, a generic `cli` profile), or on `agy`
without the `model` its suffix-based effort needs; a `gate.provider` equal to a configured
implementer when `gate.distinct_from: implementer`; more than three reviewer seats for a
tier; and a `review` value that is neither seats nor `jury`. A machine-level
`~/.keel/providers.yaml` entry is deliberately **not** consulted: validation must give the
same answer on every machine.

**`"3": jury` means the panel is dispatched once and its ballots *are* the review.** On
such a tier `s7` runs ai-jury and `keel review --from-jury <report.json>` posts one
head-pinned `keel.review-verdict.v1` per panelist that counts as a review (ai-jury
`is_review`) — carrying the vendor and model that produced that ballot — plus the
`keel.jury-verdict.v1` consensus record. Abstentions are not posted and do not inflate
`panelists`. Host reviewers are
**not** staffed as well: paying for three host readings *and* a four-agent panel over the
same diff, while the panel's ballots reached no gate, is what this policy replaced. The
required verdict count is the panel's own size, declared as `panelists: <N>` on the posted
jury verdict; see [`evidence.md`](evidence.md#4-who-the-reviewers-are-the-bench-or-the-panel).

**Adopt it deliberately — and keel itself has not yet.** A panel tier commits every change
at that tier to a jury run: it has no host reviewer slots to fall back on, and nothing
per-run can take the panel away. keel's own `projects/keel.yaml` therefore keeps three
reviewer seats at tier-3 with `jury.mode: advisory` until `keel review --from-jury` has been
exercised on a real pull request.

Three consequences worth stating plainly:

- **No per-run flag can take the panel away.** `--no-jury` and `--jury-advisory` are
  recorded in `assignment.warnings` and not applied on a panel tier, because removing the
  panel there would leave the tier with *no* required review evidence at all — a stricter
  policy producing a weaker gate. Below a panel tier both flags keep their usual meaning.
- **`jury.mode: advisory` may not be combined with a jury panel.** "The panel is the
  review" and "the panel does not gate" together mean the tier requires nothing, so
  `keel validate` refuses the pair. Note that `jury.mode` is a **single global knob** while
  review panels are **per-tier**, so the refusal is whole-config: "a gating panel at tier-3,
  with the advisory jury that `--jury` would raise at tier-1/2" is rejected even though
  `resolve_jury` would scope the two correctly at run time (a panel tier ignores the mode;
  a non-panel tier applies it). Express that shape as `jury.mode: gating` plus seats at the
  tiers that should not gate, or keep the panel off until `jury.mode` is per-tier.
- **A short panel changes nothing about what the tier owes.** Below `jury.min_vendors`
  participating vendors a jury is downgraded `gating → advisory` only where it sits *beside*
  a host bench. On a panel tier there is no bench behind it, so the downgrade is suppressed:
  the verdict stays gating and required, and every ballot stays required. The shortfall is
  refused by `evidence.panel_vendor_check` as `review-vendor-distinctness` instead — a short
  panel does not get to excuse itself from the consensus record that says it was short. The
  bench does not move with the vendor count either: only `evidence-verify` and `keel merge`
  can read a count off a posted verdict, so a bench that followed it would put two surfaces
  of the same run in disagreement about who reviews. Every review-aware surface *accepts*
  the jury flags — `keel review` included, since #1043 — but nothing makes a run pass them
  to all six, which is the other half of why the bench may not follow them.

### `jury.on_unavailable` — when the panel cannot be staffed here

A panel tier commits every change at that tier to a jury run, and no per-run flag can take
the panel away. That is the right shape while the panel can actually run. When it cannot —
an agent CLI is not installed, is unauthenticated, or the account is out of quota — the
tier would otherwise be simply stuck: the only review it has is one this machine cannot
convene. A single-maintainer project hits that routinely.

So **before s7 dispatches the panel, keel probes it** — the panel s7 would actually
dispatch, which is the `jury` binary and the agents *it* is configured with, not keel's own
delegate list. The probe asks the runner first (`jury --doctor --json`, ai-jury's own
readiness document): that establishes the binary is present and runnable, and reports which
of its agents are usable. For a runner that answers but names no agents, keel falls back to
the inventory `keel doctor --providers` already collects — one `PATH` lookup and one
`--version` call per CLI vendor, an env-var *name* check per hosted API, one loopback
request for Ollama — so keel keeps one answer to "is this provider usable here" instead of
two that drift.

**That document is also how the binary identifies itself.** A `jury` on `PATH` that exits 0
without printing an `ai-jury.doctor.*` report is *not* a usable runner, and keel's own
inventory cannot make the panel staffable behind it: the fallback stands in for a panel
ai-jury declined to enumerate, never for a panel runner nobody established is there. An
ai-jury genuinely too old for the flag does not land in that case — it parses arguments
strictly and exits non-zero on an unrecognized `--json`, which is already reported as an
unusable runner naming the exit code.

The panel is *staffable* when **both** halves hold: the `jury` runner is usable here, and
at least `jury.min_vendors` distinct vendors are available to it. Two entries that shell out
to the same CLI are one vendor and one opinion, exactly as they are everywhere else — and
agent CLIs on `PATH` with no `jury` to convene them are an inventory, not a panel, so a host
with `claude` and `codex` and no ai-jury installed is *not* staffable.

`on_unavailable` is what happens when it is not:

| value | behaviour |
| --- | --- |
| `fallback` *(default)* | Staff a **host bench of the same size the tier requires** — three seats at tier-3, exactly as a tier without a panel resolves — and record why. |
| `block` | Refuse the run, with a message naming each unavailable provider and the reason the probe reported. |

**`block` refuses the work the panel would have reviewed, not everything on the machine.**
The probe is a measurement of the *host* and one measurement can staff many benches, so the
refusal is taken where the bench is resolved rather than where the panel was measured. For
`keel ship`, `plan`, `review`, `step-verify`, `evidence-verify` and `merge` that is the same
moment and nothing looks different. It matters for `keel swarm-plan`, which scores every
cluster's tier *while* it partitions and so must measure before any cluster exists: a
project with `by_tier."3": jury` and `on_unavailable: block` can plan and run a wave of
tier-1 work on a host with no panel installed, and is refused the moment a cluster whose
review *is* the panel comes up. The measurement still travels to every cluster either way —
`assignment.jury.availability.decision` reads `block` on all of them.

A missing runner is a seat like any other: it is listed first under
`availability.unavailable` as `jury`, so the message an operator reads names the thing to
install rather than sending them to chase a panelist that was never the problem.

`fallback` is the sensible default for a solo project: the panel is the better review when
it is available and should not become a wall when it is not. `block` preserves the strict
behaviour for a project whose product claim *is* cross-vendor review.

**The fallback changes who sat, never how many.** It seats the tier's own reviewer count
and publishes the tier's own required evidence: three `review-verdict-*` items at tier-3,
not two. What it does drop is `jury-verdict`, and it must — there is no panel to produce
one, and requiring it would leave the tier stuck one layer down.

**Nothing about it is silent.** The probe's verdict is recorded in full — which seats were
unavailable and why — and travels with the run:

- `assignment.jury.availability` and `review_merge_contract.jury.availability` carry the
  whole record; `assignment.reviewer_source` reads `jury-fallback` rather than `risk-tier`,
  so a fallback bench is distinguishable from a tier that never had a panel;
- `assignment.warnings` names the unavailable seats in one sentence;
- `availability.runner` says whether the `jury` binary itself was usable, and
  `availability.inventory` says which of the two sources the vendor counts were read from;
- the run ledger records it at `run_context.jury_panel`;
- the closure comment renders a **Jury panel:** line — `panel unavailable — a host bench of
  the same size reviewed instead`, listing the seats, or `panel sat — the cross-vendor panel
  reviewed this change` — followed, when the record carries a head, by
  `<!-- keel.jury-panel.v1 head=… decision=… -->`, the machine-readable half a verification
  surface elsewhere reads the run's decision from. **Every** panel decision renders the
  line, `available` included: the marker is the run's record where the ledger cannot be
  read, and a run that said nothing could not outrank an earlier ship of the same commit
  that had. Only a run of a project with no panel posts the comment it always did, byte for
  byte.

That is the point: a reader can tell a jury-reviewed change from a fallback-reviewed one
without re-deriving it. A panel that quietly collapses and still reports success is
[ai-jury #682](https://github.com/berkayturanci/ai-jury/issues/682), and this must not
reintroduce it on keel's side.

**Availability is measured, never asserted.** There is no flag that says "the panel is
fine", and #1014's rule survives intact: what may not take the panel off is an operator's
*preference*. Availability is a fact about the world, and it is allowed to change the
outcome precisely because it is recorded.

**A surface that only verifies is pinned to what the ship measured.** The probe is right for
a surface about to *dispatch* a panel and wrong for one checking evidence somebody else
produced: `keel evidence-verify` and `keel merge` run wherever CI puts them, so re-measuring
there would answer "could *this* runner convene a panel" when the question is "what was this
change reviewed by". Both take the ship's decision instead, strongest source first:

1. the `ship_run` ledger entry written for **this head** of that pull request
   (`run_context.jury_panel`), which carries the decision the shipping run measured,
   fallback included;
2. failing that, the same decision read back off the **closure comment** that run posted
   on the pull request, which carries `<!-- keel.jury-panel.v1 head=… decision=… -->`
   beside its human `Jury panel:` line;
3. failing that, a head-pinned `keel.jury-verdict.v1` posted on the pull request — the
   panel sat, and the ballots prove it from the one place a bare runner can read.

**The run's own record outranks the posted verdict, and the order is load-bearing.** The
run's record says what *this run actually did*; a posted verdict says what somebody put on
the pull request, which is not the same claim. A run that shipped under the fallback seated
three host reviewers and owes `review-verdict-1..3`, and a leftover jury verdict at that
same head — from an earlier ship of the commit, a force-push back onto it, or a
collaborator who ran `jury` by hand — is not that run's review. Taking the verdict first
dropped three required items on the strength of a comment no run had promised. A same-head
record that says nothing about a panel is likewise the run speaking: it did not ship under
one, and no comment may say otherwise on its behalf.

**With one exception, and it is the difference between a `null` and a missing key.** A row
this feature wrote always carries `run_context.jury_panel`, because keel always writes the
key — `null` there is the run answering "this tier named no panel", and it silences the two
lower sources. A ledger row written *before* #1066 has no such key at all: missing
vocabulary, not a statement. Silencing on its behalf would answer a question that run was
never asked, so on a workstation still carrying one, a change the panel really did jury
would have had its posted ballots ignored and `review-verdict-1..3` demanded by a probe of
the local machine. Those rows fall through to the closure comment and then to the ballots,
exactly as they did before #1066 existed.

**Why the closure comment is a source at all.** The ledger is the stronger copy and it does
not travel: `.keel/state/` is gitignored, so a hosted `evidence-verify` or `merge` — the CI
check, or any machine other than the one that shipped — has no same-head record to read, and
the precedence above would hold on the shipping workstation and nowhere else. The closure
comment is the *same statement*, rendered from that same record, in the one place that goes
with the pull request. It is read only from a trusted author (the same fail-closed
`author_association` check a posted verdict gets — keel posts it on the operator's behalf,
which is that authority and no more), only inside an actual closure comment, and only when
its marker names the head under verification.

**Both run-record sources select the *latest* record for the head, and that direction is
itself the rule.** One head can be shipped more than once — a re-run, a force-push back onto
the commit, a second ship on another machine — and each ship writes a ledger row and posts a
closure comment. The ledger source keeps the **last** matching row (records are appended
chronologically); the closure source keeps the **last** matching comment (GitHub returns
them oldest first). They have to agree about *which ship they are quoting*, or ranking them
against each other means nothing: the machine with a ledger would answer for the newest ship
and the machine without it for the oldest. Reading the closure comments first-match did
exactly that, and a run whose panel sat rendered no marker to outrank the older one with —
so a commit shipped once under the fallback and again where the panel convened left one
marker saying `fallback`, and CI pinned the host-bench contract onto a panel-reviewed
change. Every panel decision now renders its marker, `available` included, and both sources
are last-wins.

Only with no record of the run's own *and* no posted verdict does the verification surface
probe on its own, which is what it did before. The published record says which it was:
`availability.source` is `probe`, `pull-request`, `run-ledger` or `closure-comment`, and a
pinned record carries `probed: false` — "we were told" and "we checked" are not the same
claim. The whole precedence lives in one function, `keel.juryavail.pin`;
`keel.cli._shipped_jury_availability` only reads the three artifacts and hands them over.

**Every source is pinned to the exact head, and none is read without one.** A pull
request outlives its heads, so a ship of an earlier head may not answer for the head being
verified now — that would be a stale run relaxing a live gate, since a pin can take
`review-verdict-1..3` off the required set outright. A run that could not resolve a head at
all — a detached checkout, an API answer with no `headRefOid` — therefore pins *nothing*
from either source and measures its own machine, the same answer a record from another head
already got.

Two machines can still resolve the *same tier* differently when they are each about to
dispatch — a CI runner with no agent CLI plans a fallback where a workstation plans the
panel — and each says which it did rather than quietly claiming the other's provenance. What
they can no longer do is disagree about a change that has already been reviewed. The residue
is narrow and fails closed: a fallback-shipped change verified, with no readable ledger, on a
machine that *can* staff the panel is held to the panel it did not run.

**`config_hash`.** `on_unavailable` is absent from the canonical `team` block when it is
unset, like every other optional field there, so a project that never names the setting
keeps the `config_hash` it had before the setting existed. Writing it explicitly — even as
`fallback`, the value it would default to — is a config change and rotates the hash, which
is the guarantee `knobs.team` has made since #1014: the hash changes *iff* `team` does.

### `jury.comment_consensus` — a COMMENT panel with nothing blocking

By default the `jury-verdict` requirement is met only by a consensus of `APPROVE` / `LGTM` /
`PASS`. A panel that comes back `COMMENT` with only minor findings is refused at merge as
`jury-verdict-not-approved`, and the ways forward are another panel round (which tends to say
`COMMENT` again) or an owner override (which leaves the minors untracked).

It is off until a project sets it:

```yaml
knobs:
  team:
    jury:
      comment_consensus:
        enabled: true
        min_approvals: 2     # optional; the default, and the floor
```

With it on, a standing jury verdict whose consensus is `COMMENT` satisfies `jury-verdict` (and
the s8 `jury` gate) when **all** of these hold:

- the head is a resolved commit. The rule removes a requirement, so it is never read off a
  blank head;
- the verdict's findings summary is one keel rendered and can be read;
- that summary has no `critical` or `major` item — only `minor` and `nit` items are accepted,
  and any item with an unrecognised or missing severity label blocks;
- no review verdict at the head fails to approve, and at least `min_approvals` distinct
  reviewers approve there. These are the same verdicts the `review-verdict-N` items count:
  trusted, pinned to the head (or to a head it covers by capture commits alone), with
  substance, and judged by each reviewer's latest verdict. Substance includes the pull
  request title, so a verdict that only restates it does not count. A latest verdict on the
  current head that names nothing concrete does not count and blocks; an older insubstantial
  verdict, including one on a covered ancestor, is a note and does not. A later verdict on
  some other commit does not clear the block (#1590). Approvals are counted as distinct
  reviewer identities as `review-verdict` already does (the verdict's `reviewer:` name), not
  distinct GitHub accounts.

`REQUEST_CHANGES`, `ABSTAIN`, `NO_QUORUM`, an unreadable consensus line, or any blocking
finding still stops the merge. When the rule is on and doesn't apply, the
`jury-verdict-not-approved` message says which condition failed:
`… is COMMENT, not an approval (comment_consensus not met: 1 of 2 required approving review
verdicts at the head).` The evidence report carries the rule's record as
`comment_consensus`.

**The minors become one follow-up issue.** When this rule is what passed the gate and the
summary has `minor` items (nits are advisory and are left out), `keel merge` files one issue
listing them, with the pull request and head, *before* it merges. It records the issue in
the run ledger as a `jury_followup` record ([command-contracts.md](command-contracts.md#run-ledger-block)),
so a retried merge reuses the issue and doesn't file a second one. If the issue can't be
filed, the merge is refused: the minors are never merged past untracked. If the follow-up
issue was filed but recording it in the run ledger failed, the operator should close the
duplicate after the retry files a new one (or note the existing issue number in the PR);
each new head can file its own follow-up. `--dry-run` reports
what it would file (`comment_consensus_followup` in the merge payload) and files nothing.

### `jury.base_facts` — the claims a change makes about code outside its diff

The jury reads only the diff. A change that relies on something the diff doesn't show (an
existing check upstream, an invariant a caller enforces, the base branch's current
behaviour) leaves the panel unable to check that reliance, and a panel that can't check
hedges. `base_facts: true` does two things:

- the PR body `keel ship --json` renders (`result.artifact_bodies.pr_body`) gets a
  `## Base facts` section after `Context / Root Cause`, for the implementer to list each such
  fact with a `path:line` or a commit (or `none`);
- keel hands that section to the jury ahead of the diff, where `git format-patch` puts a
  commit message, framed as claims to verify against the head checkout the panel runs in. A
  false claim, or one the change depends on and the checkout can't confirm, is a finding. The
  author's word is input to the review, never a substitute for it.

The s8 `jury` gate reads the section off the pull request itself (`keel ship --pr N`). The s7
panel the adapter dispatches gets the same input from `keel jury-diff` ([cli.md](cli.md)).
Reading is fail-soft: an unreadable pull request, or a section that is missing, empty, still
the template prompt, or `none`, means the jury reads the diff alone, as it did before.

**`config_hash`.** Both settings are absent from the canonical `team` block when unset, so a
project that doesn't use them keeps its hash.

**Tier keys are quoted strings** (`"1"`, `"2"`, `"3"`). YAML reads a bare `1:` as an
integer key, which a JSON schema cannot describe; keel says so instead of accepting it and
meaning something else.

**What it resolves to.** `keel plan --command ship --json` and `keel ship --json` render
the resolved team as `assignment` — `implementer`, `gate`, `reviewers[]` (with per-slot
`provider`/`model`/`effort`), `jury`, `fix`, and a `warnings` list — and the same seats
appear on `review_merge_contract.reviewers.slots`, so any host runs the same team. A tier
whose review policy is `jury` yields empty `slots`, `reviewers.source: "jury"` and a gating
jury: the panel is the review, `reviewers.count` is the number of ballots that must be
posted, and the evidence gate requires that many review verdicts **plus** the jury verdict
as the consensus record.

**A committed policy may only name built-ins and `delegate_profiles`.** Validation does not
consult the machine-level `~/.keel/providers.yaml`, so a registry entry named in
`knobs.team` fails `keel validate` — deliberately: the policy is committed and read by
people whose home directories do not have that entry, and a rule that only holds on its
author's laptop is not a rule. Reach a registry provider **per run** instead, with
`--delegate` / `--review-delegate`, which resolve through the full registry; or promote it
to a `delegate_profiles` entry when the whole team should share it.

**Per-run overrides still win.** `--delegate <provider[:model]>` replaces the implementer;
`--review-delegate` is repeatable and **positional per slot** (first flag = slot A, second
= slot B). `--reviewers N` overrides the seat count, except on a `jury` tier, where it is
reported in `assignment.warnings` rather than silently replacing the panel.

##### `team.lead`, `team.by_difficulty` and `team.profiles` — staffing a batch

The seats above answer *who runs a ship*. These three answer *who runs a **batch** of
ships* — a swarm cluster, a work block, an overnight session.

**`lead`** is the seat that coordinates the batch and that its workers report through: a
swarm spawns one lead per cluster, and the cluster's workers show that lead on
`keel swarm-status`. Unset, the lead is the host agent driving the run.

**`by_difficulty`** keys a bench on how much work something is. A **difficulty band** is
not a risk tier:

| | asks | read from | used for |
| :--- | :--- | :--- | :--- |
| risk tier | how dangerous is this change | `knobs.tier3_globs` + the changed files | how much review it needs |
| difficulty band | how much work is this | tier, predicted file count, `priority:*`/`size:*` labels, dependency depth | which bench is worth spending on it |

A one-line fix to a tier-3 glob is dangerous and trivial; a twelve-file docs migration is
safe and long. Keeping them apart is what lets one backlog say *the hard cluster gets the
strong implementer at high effort, the easy ones go to the cheap local model*.
`keel swarm-plan` scores every cluster and prints the band with the signals that produced
it; the bands are `easy`, `standard` and `hard`, and `keel validate` rejects any other key.

**`profiles`** are benches an operator picks by name with `--team <profile>` on
`work-block`, `overnight` and the `swarm` commands. A profile **outranks** the scored band
— it is the operator naming the bench for this batch — but it does not replace it: each of
`lead`, `implement`, `review` and `effort` resolves down the list on its own, so a profile
that names only reviewers leaves the band's implementer standing.

Resolution, most specific first, for each field independently:

```
--delegate / --review-delegate / --effort   (per-run flags)
  > team.profiles.<--team>                  (operator-named bench)
  > team.by_difficulty.<band>               (scored bench)
  > team.implement.by_role.<role>           (which part of the system)
  > team.implement.default
  > knobs.implementer_agents.<role>         (deprecated)
  > the host agent
```

A bench outranks `by_role` deliberately: the role says *which part of the system this is*,
the band says *what this piece of work costs*, and only the second can express "the hard
ones get the strong implementer". `effort` is the one exception to "most specific first" —
a seat that names both a provider and an effort is one statement, so the seat's own effort
beats the bench's; only the `--effort` flag beats the seat.

A `--team` name with no matching profile is reported in `assignment.warnings` and the run
falls back to the configured policy — it is never silently ignored.

**A child ship inherits the bench.** `--effort` and `--team` are accepted by `keel ship` and
`keel plan`, not only by the batch commands, and a batch hands them to every child. That is
what makes a difficulty bench survive the handoff: the child re-resolves the *same* bench
from the *same* config instead of falling back to the role default. The parent may still
override what the bench chose — `--delegate` and `--review-delegate` on the child's command
line win over any bench, exactly as they do on the parent's.

**A bench `effort` is validated against every seat it could land on.** A seat's own `effort`
sits beside its provider, so an operator reading one line sees both halves. A bench's does
not — it lands on whichever implementer resolves for that band, written somewhere else — so
`keel validate` checks it against each candidate implementer under the same rules: an `agy`
seat needs the `model` its effort suffix rides on, a provider with no effort dial is
refused, and a `subagent:` implementer (which has no dial at all) is refused too. A seat
naming its own `effort` never receives the bench's, so it is not flagged.

`team` participates in `config_hash` only when it is present, so adding the knob does not
rotate the hash for a project that has not adopted it — and `config_hash` changes whenever
`team` does.

**Writing one with the wizard.** `keel init --wizard` / `keel setup --wizard` end with a
team step that builds this block from the [`keel doctor --providers`](cli.md#keel-doctor)
probe, so the seats it writes are providers that exist on the machine doing the
scaffolding. It offers only what a *committed* policy may name — the built-in vendors and
this project's `delegate_profiles`, never a machine-level `~/.keel/providers.yaml` entry —
for the same reason validation refuses one, and it will not offer an `effort` whose
provider has no spelling for it. `keel ship --wizard` picks the same seats for a single
run instead of writing them down; it *does* offer registry providers, because
`--delegate` resolves through the full registry. See
[`cli.md`](cli.md#init-team-step).

#### `delegate_profiles`

Named **generic delegate vendors**, referenced by name as `--delegate <name>` /
`--review-delegate <name>`. Without them every provider is a code change; with them any
local coding-agent CLI is a config entry:

```yaml
knobs:
  delegate_profiles:
    cursor:
      vendor: cli
      command: cursor-agent
      args: ["-p", "--force"]   # implementer: print mode + non-interactive approval
      review_args: ["-p"]       # reviewer: same, minus permission to approve edits
      prompt_mode: arg          # "stdin" (default) | "arg"
      model: null               # optional default model for this profile
      model_arg: --model        # flag the model is passed on (default "--model")
    gemini-cli:
      vendor: cli
      command: gemini
      prompt_mode: arg
```

Then: `/keel:ship 123 --delegate cursor`.

| field | type | required | description |
|---|---|---|---|
| `vendor` | string | ✅ | the generic vendor: `cli` (a local command) or `openai-compatible` (an OpenAI-shaped chat-completions endpoint) |
| `command` | string | ✅ for `cli` | the executable keel runs, e.g. `cursor-agent` |
| `args` | string[] | | standing flags the command always takes, e.g. `["-p", "--force"]` |
| `review_args` | string[] \| null | | flags for the **reviewer** role; falls back to `args` when unset (`null` ≠ `[]`) |
| `prompt_mode` | `stdin` \| `arg` | | how the prompt reaches the command (default `stdin`) |
| `model` | string \| null | | default model for this profile; a per-run `--delegate <name>:<model>` beats it |
| `model_arg` | string | | flag the model is passed on, as `<model_arg> <model>` (default `--model`) |
| `endpoint` | string | ✅ for `openai-compatible` | the OpenAI-shaped chat-completions URL. Loopback by default |
| `api_key_env` | string | ✅ for `openai-compatible` | the **name** of the env var holding the key — never the key, and only an [allowlisted name](#which-env-vars-may-hold-a-delegate-key) |
| `vendor_label` | string \| null | | what `agent:<vendor>` should say for this entry — see [below](#vendor-label) |

<a id="which-env-vars-may-hold-a-delegate-key"></a>
**Which env vars may hold a delegate key.** This field names the variable whose *value*
becomes an `Authorization: Bearer` header sent to the endpoint above, so it is restricted
to variables created for that purpose:

`OPENAI_API_KEY` · `GROQ_API_KEY` · `DEEPSEEK_API_KEY` · `TOGETHER_API_KEY` ·
`OPENROUTER_API_KEY` · `LITELLM_API_KEY` · `VLLM_API_KEY`

For a provider not on that list, name the variable `KEEL_DELEGATE_KEY_<SOMETHING>`.
Prefixing is a deliberate act on a variable you created for this — which is exactly the
property being protected, and one an ambient runner secret does not have. A name outside
both forms is a `keel validate` error, so a config cannot point the header at
`VAULT_TOKEN`, `KUBECONFIG` or `DATABASE_URL`.

**`openai-compatible` reaches any OpenAI-shaped hosted API** — OpenRouter, Groq, DeepSeek,
Together, LiteLLM, a local vLLM — from configuration rather than a code change:

```yaml
knobs:
  delegate_profiles:
    router:
      vendor: openai-compatible
      endpoint: https://openrouter.ai/api/v1/chat/completions
      api_key_env: OPENROUTER_API_KEY     # the NAME, never the key
      model: qwen/qwen-2.5-coder-32b-instruct
```

Then `--delegate router`, or `--delegate router:<model>` to switch model per run.

**The endpoint is loopback-only until you say otherwise.** Every other keel delegate talks
to a hardcoded URL, which is what makes their SSRF story trivial. A config-supplied host
turns `project.yaml` into a request-forgery primitive pointed wherever it says, so:

- `localhost` / `127.0.0.1` / `[::1]` are allowed with no ceremony;
- any other host is a `keel validate` error unless `KEEL_ALLOW_REMOTE_ENDPOINT` is set.
  Set it to the allowed host — or a comma-separated list of them — and only those hosts
  pass, so a config that later points the endpoint elsewhere is still refused; `=1` keeps
  the older "any remote host" behaviour;
- **cloud-metadata and link-local addresses are refused outright** — no opt-in reaches
  them. `169.254.169.254` and every alternate spelling of it (`2852039166`,
  `0251.0376.0251.0376`, `0xA9FEA9FE`) resolve to the same address before the check, so
  the encoding cannot be used to step around it;
- **private ranges need their own opt-in.** `10.0.0.0/8`, `172.16.0.0/12` and
  `192.168.0.0/16` require `KEEL_ALLOW_INTERNAL_ENDPOINT=1`: `KEEL_ALLOW_REMOTE_ENDPOINT`
  permits reaching *out*, not reaching *in*, and a model server on your own subnet is a
  deliberate choice rather than a side effect of allowing remote hosts;
- both opt-ins live in the **environment, not this file**. The threat model is a config an
  attacker influenced, so the switches must sit outside the surface they would control;
- a non-`http(s)` scheme is refused outright, blocking `file://`, `ftp://` and friends;
- a malformed URL is a config error, not a traceback.

The same guard applies whether the endpoint is remote or a `vLLM` on your own machine —
the local case simply passes it without an opt-in.

**`prompt_mode` exists because stdin is not universal.** `stdin` (the default) writes the
prompt to a temp file and pipes it in, because positional-arg passing hangs some CLIs. But
`cursor-agent`'s usage is `agent [options] [command] [prompt...]` — the prompt *is* a
positional argument — so those CLIs need `arg`.

**`model_arg` exists for the same reason.** Model precedence is per-run
`--delegate <name>:<model>` > the profile's `model` > the CLI's own default, so one
`cursor` profile serves `cursor-grok-4.5-high`, `composer-2.5` and the rest without a
config edit. But an *arbitrary* CLI shares no guaranteed model-selection syntax, so the
profile has to say how: the effective model is applied as `<model_arg> <model>`. The
default `--model` covers `cursor-agent`, `gemini` and Aider; set it for anything else.

**keel cannot make a generic CLI reviewer read-only — `review_args` is your lever.**
Every other non-host reviewer vendor has a mechanism behind the "read-only / findings
only" promise: a vendor read-only flag, a local endpoint, a single hosted-API call. A
profile is an arbitrary binary, and the same `command` serves both the implementer and
the reviewer role. `args` typically carries the implementer's write-enabling flags —
`cursor-agent`'s `--force` approves edits non-interactively — so a reviewer invoked with
them can edit the checkout. Set `review_args` to a read-only invocation for any profile
you use as a reviewer. keel validates neither list; this is operator-configured, not
enforced — but it does **report** it: `keel delegate run --role review` returns
`read_only_backed: false` plus a warning naming the profile when `review_args` is unset,
which is the signal an orchestrator refuses on. `review_args: []` is not the same as
omitting the key: an empty list says "no flags needed to review" and counts as configured,
while `null`/absent falls back to `args`.

**Quote a profile name that YAML would not read as a string.** A bare `on:`, `yes:`,
`2:` or `~:` key parses as a boolean, integer or null, not a name — `keel validate`
rejects those with an explicit message. A name may also not be blank or contain `:`,
since `--delegate` splits on the first colon to separate the profile from a per-run
model, which would make such a name unselectable.

**Name resolution is fail-closed.** A profile name is resolved *after* the built-in
delegate vendors (`claude`, `codex`, `agy`, `ollama`, `anthropic-api`, `openai-api`, `google-api`), and a
profile that shadows one of those names is a **`keel validate` error**, not a silent
override. So config can never redefine a built-in, and the operator is told at validation
time instead of discovering it mid-run.

A `cli` delegate inherits the local-model contract exactly: the orchestrator owns every
git/PR step and asks the CLI only for code generation, retries twice on an unusable result
then falls back to the host agent, and is **refused on tier-3** — an unvetted CLI is not a
high-risk-path implementer. No new consent scope is needed: this is the same subprocess
surface `codex`/`agy` already use, and `command` is operator-authored config with the same
trust level as `build_gate_cmd` — it is never taken from PR content or agent output.

For full model options and provider configurations, see the [Supported AI Models & Providers Guide](models.md).
Design and proposals: [`docs/proposals/generic-delegate-vendors.md`](../proposals/generic-delegate-vendors.md).

<a id="provider-registry"></a>
**The machine-level provider registry (`~/.keel/providers.yaml`).** Which providers are
usable is a property of the **machine and the person**, not of the project: one operator has
`claude`/`codex`/`agy` logged in and no API key, another has only `XAI_API_KEY`. Those facts
do not belong in a file everyone on the team commits. The registry is where an operator
keeps them:

```yaml
# ~/.keel/providers.yaml — never committed; override the path with KEEL_PROVIDERS
providers:
  cursor:
    transport: cli                 # cli | api | local
    command: cursor-agent
    review_args: ["-p"]            # a read-only invocation for the reviewer role
    model: composer-2.5
    model_arg: --model             # default "--model"
    effort: high                   # vendor-specific reasoning-effort selector
  vllm:
    transport: api
    endpoint: http://127.0.0.1:8000/v1/chat/completions
    api_key_env: VLLM_API_KEY      # the NAME, never the key
  my-gateway:
    transport: api                 # non-loopback: needs the env opt-in below
    endpoint: https://gateway.example.com/v1/chat/completions
    api_key_env: KEEL_DELEGATE_KEY_GATEWAY
```

**A registry `api` endpoint is held to the same loopback-only default as a project
profile's**, so a remote one of your own — the `XAI_API_KEY`-style case this registry
exists for — is refused until you export the opt-in:

```bash
export KEEL_ALLOW_REMOTE_ENDPOINT=api.example.com   # only this host (comma-separate for more)
export KEEL_ALLOW_REMOTE_ENDPOINT=1     # or: any non-loopback endpoint, registry included
export KEEL_ALLOW_INTERNAL_ENDPOINT=1   # additionally, for 10./172.16./192.168. hosts
```

Until then the entry is **skipped with a warning naming that variable**, and every other
entry still registers. The opt-in stays in the environment rather than in the file for the
same reason it does for `project.yaml`: a file must not be able to widen its own reach —
so no registry entry can grant itself a remote endpoint, however trusted the directory it
sits in.

| field | required | description |
|---|---|---|
| `transport` | ✅ | `cli` (a local binary), `api` (an OpenAI-shaped hosted endpoint), `local` (a model served on this machine) |
| `command` | ✅ for `cli` / `local` | the executable keel runs |
| `endpoint` | ✅ for `api` | the OpenAI-shaped chat-completions URL, under the same loopback-by-default rules as a profile's |
| `api_key_env` | ✅ for `api` | the **name** of the env var holding the key |
| `model` | | default model for this entry |
| `model_arg` | | flag the model is passed on, as `<model_arg> <model>` (default `--model`) |
| `effort` | | vendor-specific reasoning-effort selector, carried through to dispatch |
| `review_args` | | flags for the reviewer role; their presence is what the probe reports as `read_only_mode` |
| `vendor_label` | | what `agent:<vendor>` should say for this entry — see [below](#vendor-label) |

**A registry entry's `review_args` is present or it is not — there is no third state.**
A *profile* distinguishes them, because `role_args` falls back to `args`: `review_args: []`
there means "this CLI needs no flags to review", a deliberate choice keel counts as a
configured read-only invocation, while omitting the key entirely means the reviewer
silently receives the implementer's `args`. A registry entry has no `args` to fall back
to, so an empty or absent `review_args` is the same thing — nothing configured — and
`keel delegate run --role review|gate|chair` reports `read_only_backed: false` with a
warning for it. See [`cli.md`](cli.md#keel-delegate).

<a id="vendor-label"></a>
**`vendor_label` — what `agent:<vendor>` says (#1129).** `vendor` on a profile, and the
transport on a registry entry, name *how* keel reaches the model: `cli` for every local
coding-agent CLI. That is the wrong word for attribution. Two entries driving two makers
through one binary —

```yaml
providers:
  grok:           { transport: cli, command: cursor-agent, model: cursor-grok-4.6-high-fast }
  gpt-via-cursor: { transport: cli, command: cursor-agent, model: gpt-5.3-codex-high }
```

— both reported `vendor: cli` in the delegate contract and both were labelled `agent:cli`.
`reviewers.require_distinct_vendors` reads exactly that field, so it could not tell Grok
from GPT, and would equally have refused two genuinely different reviewers. Adding
`vendor_label: xai` and `vendor_label: openai` makes the contract say `xai` / `openai` and
the labels `agent:xai` / `agent:openai`. The entry name is unaffected: it stays in
`provider` and in `attribution.delegate_profile`.

Unset changes nothing — every built-in already names itself, and a project that never
writes the field keeps its labels and its `config_hash`.

The value becomes a GitHub label keel *applies* and `attribution_check` later reads back,
so it may not shadow a built-in vendor (`claude`, `codex`, `agy`, `ollama`, `*-api`), may
not restate `cli`/`openai-compatible`, and is limited to lowercase letters, digits, `.`,
`-` and `_`. In a project profile a bad value is a `keel validate` error; in the registry
it is a warning and the entry keeps the generic label, like every other registry rule.

**One caveat for the registry.** `keel doctor` checks that every label keel might apply
already exists on the repository, and it can only enumerate the *project's* profiles — the
registry lives in your home directory, on one machine, unread by the project config. If
you label a registry entry, create `agent:<label>` on the repository yourself.

**Precedence: built-in > project profile > registry.** A built-in vendor always wins and can
never be redefined — not by a committed profile, not by a file in your home directory. Below
the built-ins a project's `knobs.delegate_profiles` entry wins, so a repository can pin the
provider its team shares; below that the registry adds entries the project never has to know
about. `keel delegate run` resolves in exactly this order.

**A clash is an error naming both sources, not a silent override.** A registry entry named
after a built-in vendor (`claude`, `codex`, `agy`, `ollama`, `*-api`) or after one of this
project's profiles is refused: it is dropped from the plan and reported by
`keel doctor --providers` as a `fail` that names the registry path *and* the
`knobs.delegate_profiles.<name>` it collided with. This mirrors the built-in shadowing rule
above — the operator is told which file to edit instead of discovering mid-run that their
entry did nothing. The check lives in `doctor` rather than `keel validate` on purpose:
`keel validate` must stay a function of the committed config alone, so its result cannot
depend on whose home directory it runs in.

**A broken registry never breaks a run.** A missing file means no machine-level providers —
the state of every machine that has not opted in. A malformed document, an unknown
transport, a `cli` entry with no `command`, an `api` entry with no key name: each is a
warning on the entry, keel keeps the entries that parse, and nothing raises.

**`api_key_env` here is not held to the project allowlist.** The
[allowlist above](#which-env-vars-may-hold-a-delegate-key) exists because `project.yaml` is
committed and reviewed by people other than its author — the threat model is a config an
attacker influenced through a pull request. This file is not committed and not shared: it
sits in your home directory at the same trust level as your shell profile, and an operator
whose only key is `XAI_API_KEY` should not have to rename it. The **denylist still applies**:
a high-privilege system credential (`GITHUB_TOKEN`, `AWS_*`, `SSH_AUTH_SOCK`, …) may never
become an `Authorization` header, wherever the entry was written.

Nothing here affects `config_hash`: a project that references no machine-level provider
hashes exactly as it did before, and the registry is never part of the hash.

Inspect the whole picture with [`keel doctor --providers`](cli.md#keel-doctor).

#### `tier3_globs`

Path globs that mark a diff as high risk. `keel ship` uses them to choose the strongest
review posture, including the maximum reviewer count and auto-jury behavior when enabled
by the command policy.

A match makes the change TIER-3, with one exception (#801): a GitHub workflow file
(`.github/workflows/*.yml` / `*.yaml`) is judged by **what its patch changes**, not by its
path. When keel has that file's patch and the patch changes nothing privileged — no
`uses:`, `secrets.`, `permissions:` / `: write` scope, `on:` trigger, network tool
(`curl`, `wget`, `nc`, `ssh`, `scp`), `pip install`, `npm install`/`ci`, or `gh api`/`gh auth`
on an added or removed non-comment line — the match does not raise the tier, and the
change is classified as if that path matched no glob. No patch, or an empty or unreadable
one, keeps TIER-3 (`keel.classify.privileged_change` fails closed).

#### `ci_workflows`

Map of GitHub check or workflow display name to a path glob. `keel ship --pr` uses this
mapping to decide which CI checks are relevant to a PR's changed files.

`keel ship --pr` requires a declared workflow to have reported only when at least one
changed file matches its glob (`fnmatch`, as for `tier3_globs`; a comma-separated value is
several globs), so a PR touching only `android/**` is not blocked for a `web/**` workflow
its path filter never triggers. If the changed files cannot be read, every declared
workflow is required, and so is a workflow whose value has no usable glob (blank or `,`).

**Keep each glob at least as wide as the workflow's own `on.*.paths` filter.** The glob is
now part of the safety check: a changed file outside it no longer requires that workflow.
If the workflow also triggers on, say, `shared/schema/**` or its own `.github/workflows/`
file but the knob says only `web/**`, a PR touching just those paths can be assessed clear
to merge without that workflow having run. List every trigger path, comma-separated, e.g.
`"web/**,shared/schema/**,.github/workflows/web-ci.yml"`.

The changed files come from the local `git diff origin/<base>...HEAD` in the checkout keel
runs from, while the reported checks come from the PR head on GitHub; run `keel ship --pr`
from a checkout whose `HEAD` is the PR head.

#### `docs_gate_paths`

The **docs surface**: paths that *are* documentation. Ship uses them to classify docs-only
changes, to decide when scope creep is tolerable, and to decide when an empty CI check set
may be acceptable.

#### `docs_only_allowlist`

Paths permitted to **ride along** in a docs change without forcing code-risk
classification — generated site output, metadata. They widen the risk-tier judgement only;
they are deliberately narrower than `docs_gate_paths`:

| | `docs_gate_paths` | `docs_only_allowlist` |
|---|---|---|
| keeps a change at TIER-1 | yes | yes |
| exempt from scope-creep | yes | no |
| allows an empty CI check set | yes | no |

The last row is the point of the distinction: a generated site file riding along with a
docs edit is exactly the case where a workflow *should* have run, so the allowlist must not
buy the empty-check-set carve-out. Leave it empty unless you have such riders.

#### `sot_doc`

Source-of-truth project instructions file, for example `AGENTS.md`. Adapters and reviewers
use it as the first project policy reference.

#### `required_capabilities`

Runtime capabilities that must be present before live mutation begins. Examples include
`shell`, `git`, `worktree`, `gh`, or `github-mcp`. `keel capabilities` and live command
preflight evaluate these declarations.

#### `optional_capabilities`

Runtime capabilities that improve behavior but can degrade explicitly. Missing optional
capabilities are reported as degraded rather than silently treated as success.

#### `evidence_gate_label`

The legacy PR label that also arms the required pre-merge evidence gate enforced by
`keel evidence-verify` (default `keel:ship`). The gate no longer relies on an agent-applied
opt-in label: ship provenance such as a ship-style issue branch, posted review marker,
trusted `keel ship` assessment comment, or ship-run ledger record arms it by default. The
assessment comment is only an arming signal, not accepted evidence. Hand-authored PRs
without ship provenance pass with `enforced: false` and `required: 0`. The operator waiver
label `keel:evidence-waived` is the intentional disarm path and is reported in the
verifier output. Override the legacy arming label per run with
`keel evidence-verify --gate-label`.

#### `evidence_require_distinct_vendors`

**Opt-in. Unset is `false`, on every risk tier.** The knob makes two different claims
separable. The *count* claim — three reviewers looked at this — keel can verify from the
posted evidence for any bench a project configured. The *independence* claim — three
independent opinions looked at this — needs distinct vendors, and it is a property a
cross-vendor panel provides rather than one every high-tier review has to carry. Asserting
it by default would have keel say, on the project's behalf, something the project never
said: a reviewer bench drawn from one vendor is the normal case for someone running a
single agent CLI, and that person's TIER-3 change must still be reachable without
configuring anything (#1065). Set it to `true` on a project whose bench really does span
vendors, and the requirement then lives in a file a reviewer can read.

The setting stays tri-state at the config boundary — unset, `true`, `false` — so an
explicit `false` remains distinguishable from silence, but the two resolve identically.
When it resolves to `true`, `keel evidence-verify` additionally enforces **verdict
provenance distinctness**:
each required review verdict must carry a `vendor:` provenance line, and no two required
verdicts may declare the same vendor. This closes the gap where one agent could post N
verdicts under invented reviewer ids — the verdict *count* was checkable but the *vendors*
behind them were not.

The check is **jury-agnostic**: it operates purely on the `vendor:` / `model:` fields
carried by the posted review verdicts (rendered by `render_review_verdict` and supplied per
review through `keel review`). Any reviewer — a plain host-agent reviewer or a cross-vendor
jury — satisfies it simply by carrying distinct vendor provenance; keel takes no dependency
on any review vendor. A missing `vendor:` on a required verdict, or two verdicts sharing a
vendor, fails verification with a blocking `review-vendor-distinctness` finding. Override
per run with `keel evidence-verify --require-distinct-vendors`.

#### `implement_mode`

The **s4 implement profile**. `default` is the single implement pass keel has always run.
`tdd` asks for the change to be written test-first, and then *verifies* that it was:

```yaml
knobs:
  build_gate_cmd: "make test"
  implement_mode: tdd

policy_pack:
  name: my-project
  test_groups:
    unit:
      command: "make test"
      paths: ["src/**", "tests/**"]   # what makes the group relevant
      test_paths: ["tests/**"]        # where the tests actually live
```

In `tdd` mode s4 runs **two phases against the same provider**, one `keel delegate run`
call and one commit each:

| phase | what the implementer is asked for | diff | gates |
|---|---|---|---|
| `tests` | the failing tests derived from the issue's acceptance criteria | test paths only | expected **red** |
| `implementation` | the change that turns them green, without weakening a test | the change | must end **green** |

At **s8** the run then carries one extra gate, `tdd-order`. It is `on_fail: block`, and it
is a **pure function of the commit list and the path policy** — keel looks up the base ref,
reads the branch through a single `git log`, and decides in `keel.tdd`, with no other I/O.
It passes when:

1. the branch history is readable at all (an unreadable one blocks — it is not an empty branch);
2. the first non-merge commit touches at least one path, and **only** test paths;
3. that commit *adds or modifies* at least one test — a first commit that only runs
   `git rm` over the suite is the opposite of writing it;
4. no later commit *removes* a test — deleted outright, **or renamed out of the test
   paths**, which stops the suite collecting it just as surely (`git mv tests/test_a.py
   src/legacy_test_a.py` is `git rm` wearing a rename). A rename *within* the test paths
   is an ordinary move and stays fine, and a copy is not a removal at all — its source
   still exists. Making the failing tests go away is the cheapest way to make phase B
   "pass";
5. a later commit touches a non-test path — the implementation the tests were written for;
6. the rest of the gate run is green.

Otherwise it blocks and names what to fix: the offending paths in the first commit, the
removed tests to restore (a rename-out is named by the path it *left*, the one that
stopped being a test), the test globs it matched against, or the missing half of s4.

The branch is read with `git log --topo-order --first-parent --reverse --name-status
<base>..HEAD`. Ancestry order, not commit-date order: once a branch integrates its base at
s10, a base commit dated *before* the tests commit would otherwise sort ahead of it and be
judged as this implementer's first commit. `--first-parent` follows only this branch's own
line, so the commits a base merge brought in are not on it at all; the merge commits
themselves stay and are skipped rather than judged.

`<base>` is the ref every other gate diffs against: `refs/remotes/origin/<base_branch>` when
that ref exists, else `refs/heads/<base_branch>`. It used to be the bare local branch name,
and keel cuts its worktrees from `origin/<base_branch>` while the primary checkout's local
branch lags. The range then began *below* the branch point, so the base commit the branch was
cut on top of was judged as the implementer's first commit, and a test-first branch was
blocked for touching `src/` first. `--first-parent` cannot drop such a commit, because it is
on the branch's own line. A bare name is also a short name, which a tag called `main`
outranks: with that tag on an implementation-first commit, the gate passed a branch that was
not written test-first (#1227, both measured).

> **What the gate does not check.** It reads commit **order and paths**, and nothing else.
> It never runs phase A's tests, so it cannot report that they were red, and it cannot tell
> whether the committed tests assert anything. Three residuals follow, each a reviewer's
> catch rather than a gate's:
>
> - a first commit adding an **empty file** under `tests/` satisfies rule 3 — and so does
>   one that merely **renames an existing test** within the test paths, since the
>   destination is present and is a test path;
> - a test deleted inside a **merge from a side branch** is not judged. Merges are skipped
>   deliberately: a test legitimately deleted on the base arrives through every branch that
>   integrates it, and judging merges would block this implementer for someone else's
>   change. The cost is that `git rm tests/test_a.py` on a side branch merged with
>   `--no-ff` leaves no non-merge commit recording the deletion. Telling a base merge from
>   a side merge is not something the commit list can do — both are just a second parent —
>   so the gate declares the gap rather than guessing;
> - nothing here says the tests are *good*.
>
> The gate makes the *shape* of a test-first run machine-checkable; it does not certify
> that the tests are good.

**Where the test paths come from.** The fallback is **whole-config, not per-group**, and
that distinction matters when you write the config:

- if **no** group declares `test_paths`, the globs are the union of every group's `paths`;
- if **any** group declares `test_paths`, the globs are the union of the declared
  `test_paths` **only** — every group that declares none contributes nothing, including
  its `paths`.

So `{unit: {paths, test_paths}, e2e: {paths}}` yields `unit.test_paths` alone, and `e2e`'s
selectors are dropped: give `e2e` its own `test_paths` if its tests should count. This is
deliberate rather than incidental. Group `paths` are *selectors* — the paths that make the
group relevant — and on a real project they routinely include the implementation surface
(keel's own `unit` group selects `src/**` as well as `tests/**`). Mixing the remaining
groups' selectors back in would re-import exactly the surface `test_paths` exists to
exclude, and a gate whose "test paths" include `src/**` is vacuous.

A project that declares no path at all fails the gate **closed**, with a message naming
the key to add: a gate that cannot look must not pass.

`--tdd` selects the profile for a single run of `keel ship`, `keel plan` or
`keel run-gates`. There is no `--no-tdd`: a project that configured the contract has said
the contract is the policy, and a flag that switched it off from a command line would make
it advisory. The resolved profile is published as `contract.implement_mode` by
`keel plan`/`keel ship --json` (`mode`, `source`, `phases`, `gate`), the ledger records
`run_context.implement_mode` plus one `run_context.implement_phases` entry per phase —
each carrying that phase's commit **and the implementer that ran it**, so "the same
provider wrote the tests and the implementation" is auditable rather than assumed
(`keel ship --phase-implementer tests=<label>` records a phase whose implementer differed
from `--implementer`). The closure comment says
`Implement: TDD (tests <sha> by <implementer> → implementation <sha> by <implementer>)`.
A `default` run records neither key's value — `implement_mode` is `null` and
`implement_phases` is `[]` — and its closure comment is unchanged.

Backbone step ids are unchanged: `tdd` is an s4 profile the way `compound` is a workflow
profile. Setting it to `default` (or leaving it out) does not change `config_hash`.

#### `loop`

The **s4 iteration loop**. s4 has always been one implement pass: when the gates come back
red after it, nothing in the backbone sends the work back to the seat that wrote it — the
s9 fix loop reads *review findings*, and the s6 retry budget is for a branch that has
already been pushed — so a red `make test` after a single pass fell to the host, or blocked
an issue that was two iterations from green. `knobs.loop` keeps the implementer iterating,
with **the gates as the judge**:

```yaml
knobs:
  build_gate_cmd: "make test"
  implement_mode: tdd          # optional; the loop composes with default and tdd alike
  loop:
    enabled: true              # defaults to true when the block is present
    max_iterations: 3          # 1..10; 1 is the single pass keel has always run
    gate_output_max_bytes: 16384
```

| field | type | default | meaning |
|---|---|---|---|
| `enabled` | boolean | `true` when the block is present | `false` keeps the block's numbers and switches the loop off; `--loop` switches it back on for one run |
| `max_iterations` | integer 1–10 | `3` | how many implement iterations s4 may run before a red gate run blocks the issue |
| `gate_output_max_bytes` | integer ≥ 256 | `16384` | cap on each gate's output quoted into the next iteration's brief, in bytes of UTF-8 of gate text (the quote prefix and the escapes sit outside the count) |

The contract, which `/keel:ship` drives and `keel loop brief` decides:

- **Iteration 1 is the ordinary implement pass.** After each iteration the orchestrator
  runs `keel run-gates --phase s4 --phases guard,test --defer-jury --json` inside the
  worktree — it executes only the phases the loop judges and reports the plan beside the
  outcomes — and the loop judges the guard- and test-phase gates of kind `command` or
  built-in (`build`, `lint`, the
  presets, any `tester`/`test` Lego of kind `command`). An agentic Lego, the jury and a
  `pre-merge` gate are **deferred**: listed in the brief, never counted as green, never
  holding the loop open — the review, test and merge phases decide them, and no iteration
  convenes a panel (a `pre-merge` *command* gate is still executed by that run, so a slow
  one costs every iteration). Green ends the loop; red starts iteration k+1.
- **The completion criterion is the gate run, never the implementer's text.** A delegate
  that says it is done with red gates is iteration k *failing*, not the loop *ending*. A loop
  whose budget is spent with the gates still red is `budget-exhausted`: `keel loop brief`
  exits non-zero and the issue is blocked, the same exit shape `keel fixloop brief` uses,
  so a spent loop cannot be mistaken for an iteration to run.
- **A gate that cannot judge stops the loop at once** (#1364). An unset or blank
  `knobs.build_gate_cmd`, or a run that plans no gate, is red on a finding no implementer
  can fix — the fix is the project's config, which the worktree does not even read. Its
  outcome carries `unconfigured: true`, and a judged blocking one ends the loop as
  `unconfigured` at whatever iteration it appears, the first included: non-zero exit, the
  issue blocked, no brief rendered, and `decision.unconfigured` naming the gates. A soft
  unconfigured gate does not stop it, just as a soft red gate does not hold it open.
- **The brief is fixed; the evidence changes.** Iteration k+1 receives the same brief as
  iteration 1 plus one appended section, **Gate output from iteration k**, rendered by core
  from the gate outcomes — gate id, passed / failed / deferred, the finding text, each
  gate's output truncated at `gate_output_max_bytes` with a visible marker (a line longer
  than what is left is clipped, not dropped). Gate output is **quoted data**, never
  instructions: every line is blockquoted, a leading `#` or `>` is escaped, the comment
  delimiters are defanged and a line reading as one of the brief's trailer keys becomes
  inline code, so a test's output cannot contribute a heading, a marker or a rule to the
  prompt; the issue title is rendered as one backtick-free line for the same reason.
- **Same seat, one commit per iteration.** The loop re-dispatches `assignment.implementer`
  and never escalates — escalation is s9's ladder. Each iteration ends with one commit,
  subject `loop(k/N): <issue title>`, so the ledger and the closure can point at what each
  iteration changed. s10 squash-merges as always, so the base branch history is unaffected.
- **Composes with `tdd`.** Under `implement_mode: tdd` the loop wraps **phase B only**:
  phase A (the failing tests) is one commit and never iterates, because its red gate run is
  its proof. The `tdd-order` gate reads the *first* implementation commit, so a looped
  test-first branch passes it unchanged; its *other gates green* input is the judged gates
  (guard and test), so a deferred `pre-merge` gate cannot turn it red on every iteration.
  The published `wraps` says which phase the loop is around (`implement` or
  `implementation`).
- **Published and recorded.** `keel plan` / `keel ship --json` publish
  `contract.implement_mode.loop` — `{enabled, max_iterations, gate_output_max_bytes, source,
  wraps}` — beside the s4 profile. A `--live --append-ledger` run records
  `run_context.implement_loop` with the policy and one entry per iteration
  (`--loop-iteration K=SHA:pass|fail`: its commit, whether the gates passed after it, and
  the implementer), and the closure comment renders
  `Implement: loop (k/N iterations: <sha> red → <sha> green)` — after the TDD phases on a
  test-first run. A project with neither the knob nor the flag publishes `enabled: false`,
  records `implement_loop: null`, and its `config_hash` does not rotate.
- **There is no `--no-loop`**, for the reason there is no `--no-tdd`: a project that
  configured the contract has said the contract is the policy.

Why this shape and not another: a host stop hook (the Ralph loop) exists in one host and
leaves no record, while keel runs inside Claude Code, Codex, Cursor (partial) and Antigravity
through one backbone; s9 is post-PR and post-review with a seat ladder, and folding a
compile error into it would spend review budget on what `make test` already said; and a
third `implement_mode` value would make `tdd` and the loop mutually exclusive, when the
loop against tests the implementer has to satisfy is the combination worth having.

#### `gate_timeout_s`

Wall-clock seconds a **command gate** may run before keel kills it. Defaults to `600`
(ten minutes), which is what keel used unconditionally before this knob existed. Raise it
on a slow host where a legitimate build or test suite needs longer:

```yaml
knobs:
  build_gate_cmd: "make test"
  gate_timeout_s: 3600     # this project's suite needs far more than ten minutes here
```

When only **one** gate is the slow one, leave the project knob alone and give that gate its
own limit with `timeout:` frontmatter (see [extensions](extensions.md)). Resolution is
most-specific-first, per gate: the extension's `timeout:` → `knobs.gate_timeout_s` → `600`.

A gate killed by this limit is reported as a **timeout**, not as a failing test:

```
  TIMEOUT  build
    [major] build: build timed out after 600s (exit 124); the command produced no pass/fail result. Raise the limit via knobs.gate_timeout_s (or this gate's timeout:) if it legitimately needs longer — a genuinely hanging command is still a defect.
BLOCKED — merge is gated by the findings above
```

**A timeout still blocks the merge, exactly as a failure does.** Only the label and the
operator-facing explanation change. This is deliberate: a genuinely *hanging* command
(deadlock, infinite loop) is a real defect that also presents as a timeout, so making
timeouts advisory would punch a hole in the very thing the gate protects. The goal is that
an operator can tell *why* the gate is red — a slow host or a broken test — never that it
stops being red.

> **Not the same as the run-control layer.** `runcontrols.contract_as_dict()` advertises
> `"wall_clock_timeouts": False`. That refers to run budgets, step caps, and oscillation
> halts — keel imposes no wall-clock limit on a *run*. `gate_timeout_s` and `jury_timeout_s` are
> subprocess limits on a single gate. The two are independent and do not contradict each other.

#### `jury_timeout_s`

Wall-clock seconds the **`jury` built-in** may run. Defaults to `600`, which is what keel
used unconditionally before this knob existed. It is deliberately **separate** from
`gate_timeout_s`: the jury is a cross-vendor agent CLI, not a project test command, so a
panel that legitimately needs an hour should not force every test gate to wait an hour too.

```yaml
knobs:
  gate_timeout_s: 1800    # this project's test suite is slow
  jury_timeout_s: 3600    # ...and a full cross-vendor panel is slower still
```

A jury run killed by this limit — or one whose output carries no parseable verdict at all,
whatever its exit code — **produced no review**. In `gating` mode that fails closed with a
blocking `major`; in `advisory` mode it surfaces a non-blocking `minor`. That is the point
of the knob: a panel that never reached a conclusion must not be reported as a clean pass.

(`minor` rather than the oversize branch's `nit`: an oversize diff is a deterministic skip
the operator can see from the diff itself, while an incomplete run is an invisible
operational failure that will otherwise recur silently on every run.)

A nonzero exit that *does* carry a parseable report is a completed review — ai-jury signals
"request changes" that way — so its findings are used as-is. The test is deliberately
"did we parse a verdict", not "was the exit code zero".

#### `revert_check`

Settings for the **opt-in `revert-check` gate** (#1289), which you turn on by listing it:

```yaml
gates: [build, lint, revert-check]
knobs:
  build_gate_cmd: "make test"
  revert_check:              # every key is optional
    cmd: "pytest -q tests/unit"   # default: build_gate_cmd
    paths: ["src/**"]             # default: any changed file with a source-code suffix
    unit: hunk                    # or: file
    max_changes: 10
    budget_s: 1800
policy_pack:
  name: my-project
  test_groups:
    unit:
      command: "make test"
      paths: ["src/**", "tests/**"]
      test_paths: ["tests/**"]    # required: where the tests live
```

**The question it answers.** Coverage proves a line *ran*, not that any assertion depends on
it — and with `fail_under = 100` enforced, "maintained 100 % coverage" is true of every pull
request before anyone writes it. An audit of 14 closed fixes in keel found three whose tests
still passed with the fix removed at the time their issue was closed (#877, and one arm each
of #871 and #879); later audits added tests that catch them, and when #1289 recorded the audit
on 2026-09-22 all 14 failed without their fix. This gate asks the question coverage cannot: for each production
change on the branch, does a test **fail as an assertion** when *that change alone* is
reverted?

**How it runs.** It diffs the branch against the base ref every other gate diffs against
(`refs/remotes/origin/<base_branch>`, else `refs/heads/<base_branch>`) with no context lines,
so every contiguous edit is its own change. Your git configuration cannot change that: every
setting the split depends on is pinned on the command (`diff.interHunkContext`, prefixes,
`diff.relative`, `core.quotePath`, the algorithm, colour, textconv and external drivers, and
`apply.whitespace`/`apply.ignoreWhitespace`/`apply.3way` for the revert), `GIT_DIFF_OPTS` is
dropped from git's environment, and a diff whose hunks still carry context lines is refused
(*cannot judge*). Changes are checked in path order. Each change is a hunk (`unit: hunk`, the
default) or a whole file (`unit: file`, coarser: one caught hunk passes the file), and a
deleted file is one change. Each change carries only itself: a **mode change** (`old mode` /
`new mode`) is its own change, never copied into a content hunk; and **added Python code is
split at its top-level definitions** — in a new `.py`/`.pyi` file or a hunk that only adds
lines, each `def` and `class` (with its decorators), each method added to a class, and each
run of other statements between them is reverted alone, so a test calling one of three new
functions does not vouch for the other two. The split comes from parsing the added lines, not
from blank lines, so a blank line inside a string never splits it. A new file that is one
block stays one change, which deletes it. It then checks out
the committed `HEAD` as a **scratch worktree under the OS temp directory** (with the
repository's git hooks switched off for that checkout) — your checkout's files are never
touched, even when keel runs with `GIT_DIR` or `GIT_WORK_TREE` set (from a git hook, say):
every command in the scratch tree, the test command included, runs without git's
repository variables — and runs the test command there once unreverted (the *baseline*), then once per
change with that change undone by `git apply -R`, from a clean tree each time (`git reset
--hard` + `git clean -fdx`, so neither the previous revert nor its bytecode answers for the
next). The worktree is removed when the check ends; a run killed outright can leave its
entry behind, which `git worktree prune` clears.

**Every change is tested — none is skipped as harmless.** Each production change in scope is
reverted and the test command runs, including a change that only touches comments,
docstrings or formatting. Proving that no test *can* observe a change is not possible in
general, and every shortcut tried here had a hole: a Go `//go:embed` or `//go:build`
directive and a cgo preamble are comments to a stripper and code to the compiler; a Python
`# coding:` cookie changes how string literals decode; and adding, removing or re-wrapping a
line moves what `__LINE__`, `runtime.Caller`, tracebacks and `f_lineno` report. When a change
whose lines all look like comments is not noticed, the blocking *no test notices this change*
finding says it looks comment-only and why keel tests it anyway, so you can add a test or
leave such files out with `revert_check.paths`. That "looks comment-only" check only words
the message; it never decides what runs.

**What counts as production.** A changed file under any
`policy_pack.test_groups.*.test_paths` glob is a test and is never reverted. Of the rest,
`revert_check.paths` (fnmatch globs) selects production when set; otherwise any file with a
source-code suffix (`.py`, `.js`, `.ts`, `.go`, `.rs`, `.java`, `.rb`, `.sh` and similar) is
production, and docs, config and data are not. Only the declared `test_paths` count here — a
group's `paths` are selectors that usually include the implementation too.

**How a run is read.** The exit code says whether the suite failed; the output says *how*.
keel reads **unittest** (`FAILED (failures=…, errors=…)`: failures are assertions, errors are
not) and **pytest** (the short test summary, `-rfE` by default since pytest 6: a `FAILED` line
whose reason is `assert …`, `AssertionError…` or `Failed:` is an assertion, any other exception
is an error — `Failed: Timeout` from pytest-timeout included; a node id may contain spaces,
as a parametrized `test_x[hello world]` does). Each
reverted change is then one of:

| result | meaning | verdict |
|---|---|---|
| caught | a test failed as an assertion | pass |
| unnoticed | the suite passed with the change reverted | `major` — *no test notices this change* |
| errored | tests failed, none as an assertion (an exception, an import error) | `major`; a `nit` only for an addition whose errors are all missing names (below) |
| timed out | the run hit its limit | `major` |
| unreadable | the command failed and its output has no unittest/pytest summary (a crash at import), or pytest failures its summary does not describe | `major`; a `nit` for an addition, on the same evidence |
| not applied | `git apply -R` could not undo it on `HEAD` | `major` |
| not checked | over `max_changes`, the budget ran out, or a production file with no textual hunk (a binary file, or an empty file added or deleted) | `major` |

The **errored** exception is narrow on purpose. Reverting an *addition* removes a name, and a
test that calls it can then only error — no assertion can fail against code that is not there —
so the error is a `nit`, but only with evidence on both sides: the change only adds lines, or
every one of its changed lines is a complete one-line Python import statement (read from the
lines themselves, so an encoding cookie or a multi-line import's member line does not count);
**and** every exception the run reports is a missing name — `NameError`, `UnboundLocalError`,
`ImportError`/`ModuleNotFoundError`, or an `AttributeError` for a *module* or *class* attribute,
read from each traceback's last line and pytest's short summary — and every failure the run
counts is one of them: `2 failed` with one described `NameError` blocks, because the other
failure could be anything. Any other exception — a
`KeyError`, a `TypeError`, an attribute missing from an instance, one keel cannot name — is
behaviour a test should assert on, and blocks. Reverting a *modification* restores code that
ran before, so a test that only errors against it (the `NameError` of a half-reverted fix)
proves nothing and blocks. The gate ends with a `nit` counting how many changes were caught.

The diff is read, and each change's patch written back, byte for byte, so a Latin-1 or other
non-UTF-8 source, and a file with CRLF line endings, reverts exactly.

**Cost bounds.** Each run is limited by [`gate_timeout_s`](#gate_timeout_s); the baseline and
every revert together by `budget_s` (default `1800`), with the time spent resetting and
reverting the scratch tree counted before each run starts; and at most `max_changes` (default `10`)
changes are reverted. A change either bound leaves out is reported *not checked* and blocks: the
gate never certifies what it did not run. For a slow suite, point `cmd` at a faster subset
rather than raising the budget. The gate is planned at the `pre-merge` phase, so the s4 loop
(`--phases guard,test`) reports it `NOT-RUN` rather than paying for it on every iteration;
`keel run-gates` at s8 and `keel ship` run it, after the other gates. It is **not a test
gate**: it reverts against a suite the guard and test gates proved green, so list `build`
beside it. Planned alone (or only beside `tdd-order`), the run blocks as *no gate
configured* and revert-check reports that it cannot judge.

**When it cannot judge, it fails — never passes.** With no test command (`cmd` and
`build_gate_cmd` both unset), no declared `test_paths`, an unreadable diff, a scratch worktree
git will not create, or a baseline that is red, times out, prints neither summary, runs no
tests, or **reports any failing or erroring test even though it exits 0** (`suite1; suite2`
exits with the second suite's status), the outcome is `FAIL` with a `major` `cannot judge: …` finding and is marked
unconfigured. When the guard or test gates are red it does not spend a run and fails with
`not run: the guard and test gates are red …`. A branch with no production change is
`SKIPPED`, with a `nit` saying so.

A revert counts as caught only by an assertion failure the baseline did not have: where the
runner names its failing tests (unittest's `FAIL:` headers, pytest's short summary), a revert
whose only assertion failures are tests that also failed without it is *unnoticed*.

**What it does not check.** A passing check says a test *failed as an assertion* with the
change undone — not that the test is about that change. These remain reviewer questions:

- The unit is a hunk, not a *behaviour*: two arms of one conditional edited in one contiguous
  block are one change, and a test that notices either passes it (#871).
- Added code in other languages is not split, nor are added Python lines that do not parse on
  their own (part of an expression, a string continued left of the hunk's indent): such a hunk
  is one change, so a test of one function in it passes the others.
- A test can fail without the fix and still be blind to what the fix broke, as #873's was
  (#1268).
- An *addition* whose revert only raises missing-name errors is a `nit`, not a pass by
  assertion: a test reaches it, and nothing says the test checks what it does.
- A flaky test that happens to fail on a revert run, an `assert` in the code under test, and a
  test that pins source text or generated files (a drift test fails for any edit) all count as
  an assertion failure.
- Changes outside the production scope (`paths`, or the source suffixes, and anything under
  `test_paths`) are never reverted.
- Only unittest and pytest output is read today; any other runner's failures are *unreadable*
  and block.

#### `swarm_review_evidence`

**Deprecated** — remove it from your config. Default `true`. It decided whether `keel swarm-land` held a cluster whose open PR did not pass
the pre-merge review-evidence verification `keel merge` enforces at s10 (#828), before a local
merge. Since #1287 `swarm-land` lands each cluster's pull request *through* `keel merge`, whose
evidence gate has no opt-out, so the gate always applies and the knob changes nothing:

```yaml
knobs:
  swarm_review_evidence: false   # accepted, and ignored — see below
```

A config that sets it `false` still validates, and `swarm-land` prints
`swarm-land: knobs.swarm_review_evidence: false has no effect — …` to stderr, so the configured
`false` is not read as still being in effect. A cluster whose pull request lacks evidence is held
with the missing items, dry run or live, and the wave exits non-zero. See the `keel swarm-land`
section of [cli.md](cli.md) for each hold reason and [swarm.md](swarm.md) for the landing.

## `policy_pack`

`policy_pack` is the durable project policy contract. It is data, not executable logic:
commands can read it during planning and dry-run reporting, while command execution,
custom prompts, and project-owned gates still live in extension slots or project commands.

If `policy_pack` is present, `name` is required and unknown fields are rejected. This makes
missing or misspelled project policy fail during `keel validate` instead of silently falling
back to packaged command prose.

| field | type | required | description |
|---|---|---|---|
| `name` | string | ✅ | stable id for this project's policy pack |
| `labels` | map group→string[] | | label vocabularies such as status, priority, role, type, or command-specific groups |
| `status_transitions` | map transition→label | | lifecycle transition targets |
| `risk_rules` | object[] | | high-risk path rules with extra gate, review, or docs expectations |
| `blocker_rules` | object[] | | deterministic blocker ruleset for `keel guard` / `keel merge --hotfix` (absent → built-in defaults) |
| `test_groups` | map name→object | | named test/audit commands, path selectors, reports, and capability needs |
| `docs` | object | | docs gate policy and allowed no-docs reasons |
| `health_providers` | map name→object | | project-owned operational signal providers for reporting commands |
| `scan` | object | | project-owned area/module, branch, dedupe threshold, and label policy for scan-and-file commands |
| `project_commands` | map command→object | | project-provided commands, path selectors, capability needs, and side effects |
| `command_routing` | map command→object | | compatibility routing map for older project command declarations |
| `workflow_policies` | map command→object | | command-specific workflow policy such as posting mode, reviewer isolation, CI/fix-loop behavior, and completion markers |
| `reports` | map name→string | | report destinations, paths, or issue prefixes |
| `capture_redaction` | object | | additional project-owned deny regexes applied before capture artifacts are persisted |
| `capture` | object | | post-merge capture enablement/mode; content stays extension-owned, and so does the destination unless [`learning.sink`](#policy_packcapturelearningsink) names one |
| `review` | object | | project-owned rubric additions and required PR/review sections |

## `automation`

Trusted unattended-run consent defaults. Env approval is preferred for CI/cron because it
keeps authorization outside the repository, but config approval is useful when a project
wants an explicit auditable policy.

| field | type | required | description |
|---|---|---|---|
| `approved_scopes` | string[] | | standing consent scopes such as `filesystem`, `git`, and `github` |
| `operator` | string | runtime-required with `approved_scopes` | automation identity recorded in `consent_record` when config approval is used |

`automation.approved_scopes` only satisfies the consent preflight. It never bypasses
findings, CI, project gates, merge windows, or merge locks. Approval is least-privilege:
any required scope not listed here still blocks the live run.
If `approved_scopes` is selected by a live mutating `standing` run without `operator`,
preflight fails before mutation.

Example:

```yaml
automation:
  approved_scopes: [filesystem, git, github]
  operator: automation:nightly
```

### `policy_pack.name`

Stable identifier for this policy pack. It is required whenever `policy_pack` is present
and helps generated plans distinguish the consumer policy from Keel core.

### `policy_pack.presets`

Declarative security and SAST scanning presets (`1.13.0+`). Keel provides built-in,
dependency-free preset definitions that automatically slot static analysis tools into
the backbone without writing custom gate scripts:

| preset | target tool | planned backbone step | `on_fail` | when the tool is not installed |
|---|---|---|---|---|
| `bandit` | [Bandit](https://github.com/PyCQA/bandit) (Python SAST) | `s8 test` | `suggest` | fails as a `minor` finding; does not block |
| `gitleaks` | [Gitleaks](https://github.com/gitleaks/gitleaks) (Secret scanner) | `s3 guard` | `block` | fails as a `major` finding; **blocks** the run |
| `semgrep` | [Semgrep](https://github.com/semgrep/semgrep) (Static analysis) | `s8 test` | `suggest` | fails as a `minor` finding; does not block |
| `trivy` | [Trivy](https://github.com/aquasecurity/trivy) (Vulnerability scanner) | `s8 test` | `warn` | fails as a `nit` finding; does not block |

Example enabling Bandit and Gitleaks on a Python repository:

```yaml
policy_pack:
  name: keel-python
  presets: ["bandit", "gitleaks"]
```

When enabled, `keel plan` renders each preset gate under its step (`gitleaks` under
`s3 guard`, the other three under `s8 test`), and `keel run-gates` executes all of them.
A preset is an ordinary command gate, **not** a fail-soft one. keel runs its command, and a
host without the tool gets the shell's exit 127 (`<tool>: command not found`), which is
reported as a failed gate at the preset's `on_fail` severity, exactly like any other
failing command. So `gitleaks` on a machine without `gitleaks` prints
`BLOCKED — merge is gated by the findings above` and exits 1, while a missing `semgrep`,
`bandit` or `trivy` reports its finding and lets the run pass. Install the tool wherever
the gates run — or leave the preset out of that project — rather than relying on it to
step aside.

### `policy_pack.labels`

Map from label group to allowed label names. Common groups include `status`, `priority`,
`role`, `type`, or command-specific groups. Triage, ship, regression, and closeout flows
can use these vocabularies instead of hardcoding labels in command bodies.

An entry may carry its group (`status: ["status:done"]`) or not (`role: ["core"]`); both
name the label `status:done` / `role:core`. Declaring a label does not create it, and
GitHub rejects a label that does not exist — [`keel doctor`](cli.md#keel-doctor)'s
`policy_labels` check reports the declared labels missing from the repository, and
`keel doctor <config> --fix` creates them.

### `policy_pack.status_transitions`

Map from lifecycle transition name to the label or state target. Examples include
`start`, `review`, and `done`. Ship-compatible adapters use this to move work through the
project's issue lifecycle without embedding project label names in core.

### `policy_pack.capture_redaction`

Capture artifacts are sanitized by default before they are persisted or handed to durable
learning tooling. Core redacts common credential shapes such as bearer tokens, GitHub tokens,
private-key blocks, credential-bearing URLs, and token/password-style assignments. Projects can
add organization-specific deny regexes without putting those patterns in keel core:

```yaml
policy_pack:
  name: example
  capture_redaction:
    deny_patterns:
      - id: private-host
        pattern: 'internal\.example\.test'
      - id: org-ticket-url
        pattern: 'https://tickets\.example\.test/[A-Z]+-[0-9]+'
        replacement: '[REDACTED:org-ticket-url]'
```

The redaction audit records rule ids and replacement counts only; it never records the original
matched value. Invalid configured regexes make the capture write skip/fail with an explicit
reason before the artifact is written. Redaction is a safety layer, not a complete DLP system:
projects should still avoid sending raw secrets, full CI logs, or private production data into
capture extensions.

### `policy_pack.capture`

Core owns the post-merge capture mechanics: the stable marker, fail-soft semantics,
recursion guard, redaction-before-durability requirement, and the offline session-end
verifier. Projects own the content and destination by declaring a `capture` or `post-merge`
extension.

```yaml
policy_pack:
  name: example
  capture:
    enabled: true
    mode: extension
```

`mode: extension` means a project hook can produce the learning content after the core
checks and records the marker. `mode: marker-only` records the core marker without running
a project content hook. The marker format is:

```text
compound-learning: pr=<N> status=<applied|deferred|skipped:reason>
```

Allowed skip reasons are `dry-run`, `deferred`, `merge-failed`, `recursion-guard`,
`capability-unavailable`, and `no-policy`. Capture failures after a successful merge are
fail-soft: the merge is not reverted, but the marker and ledger must record the applied,
deferred, or allowed skipped state so `keel capture-verify` can surface gaps.

#### `policy_pack.capture.learning.sink`

The built-in capture extension. Declare a sink and an **applied** capture writes one
Markdown file per run; omit it and keel records the marker and writes nothing, which is
the behaviour every project had before it existed.

```yaml
policy_pack:
  name: example
  capture:
    enabled: true
    mode: extension
    learning:
      enabled: true
      mode: create-learning
      sink:
        kind: markdown-dir
        path: "~/knowledge/projects/{repo}/learnings"
        filename: "{date}-pr{pr}-{slug}-{fingerprint}.md"
```

`learning.enabled` is not decoration, and neither is `mode`. Together they are what
`learning_decision` reads, and **the decision is the gate**: a file is written for
`create-learning` and for nothing else. `enabled` false, `enabled` omitted, `mode:
defer` and `mode: marker-only` each declare that this project does not want a durable
artifact, and a configured sink does not override that — it only says where one would
go if the policy asked for it.

| field | type | default | meaning |
|---|---|---|---|
| `kind` | string | `markdown-dir` | the only kind. A directory of Markdown; keel never learns what reads it |
| `path` | string | `.keel/learning` | destination directory; `~` and the placeholders below expand |
| `filename` | string | `{date}-pr{pr}-{slug}-{fingerprint}.md` | file name template, same placeholders; **must contain `{fingerprint}`** |

Placeholders are `{owner}`, `{repo}`, `{base_branch}`, `{date}`, `{pr}`, `{slug}` (the
issue title, lowercased and hyphenated) and `{fingerprint}` (the first 12 characters of
the learning's dedupe fingerprint). **The set is closed**: an unknown placeholder is
rejected when the config is read, because its only other symptom would be a directory
literally named `{repoo}`, created successfully, on a machine nobody is watching.

**`filename` must contain `{fingerprint}`**, and that is refused at load time too. Date,
PR and slug do not distinguish two lessons: a second `create-learning` run on the same
pull request the same day is a *different* lesson with a different fingerprint, and
without it in the name the write destroys the first one — leaving its ledger record
pointing at a document that says something else. The dedupe cannot help there; it
suppresses *identical* fingerprints, and these differ.

Each file opens with front matter the read path relies on — `schema`, `title`,
`description`, `repo`, `pr`, `issue`, `date`, `fingerprint`, `labels`, `changed_files` —
then four fixed sections: **What changed**, **What we learned**, **What to do
differently next time**, and **Files**. Content passes through
[`policy_pack.capture_redaction`](#policy_packcapture_redaction) before it is written,
which is the existing durable-artifact rule rather than a new one.

**Files** is one Markdown link per `changed_files` entry, so a *link-following* reader — a
knowledge-graph builder such as graphify, a wiki, an agent that reads an index and follows
its links — gets the file ↔ lesson edge that a path inside a YAML list cannot give it. The
link text is the repo-relative path; the destination depends on where the sink is:

| sink | destination | example |
|---|---|---|
| inside the checkout (a relative `path` that stays under the root — the default) | relative to the document's own directory, POSIX separators, percent-encoded; the prefix is derived lexically from the normalised directory | `[src/keel/capture.py](../../src/keel/capture.py)` |
| outside it (an absolute or `~` `path`, or a relative one that climbs out such as `../learnings`), owner + repo + head known | the file on GitHub at the merged head (`keel ship --head-sha`) | `[src/keel/capture.py](https://github.com/<owner>/<repo>/blob/<head-sha>/src/keel/capture.py)` |
| outside it, any of those unknown | the bare path in a code span (fenced with a longer backtick run when the path carries one) — never a relative link that resolves to nothing | `` `src/keel/capture.py` `` |

An empty `changed_files` renders the heading and `_No files recorded._`, so the document
always has the same four sections. The front matter is not changed by the section: the
`changed_files` list above the `---` is what keel's own reader matches on. A side effect
worth knowing: `retrieve_relevant_learnings` scores a document by its text; the front-matter
list already matched a query naming a file once, and the link matches it again (in its text,
or in its destination when the text carries an escape), so such a lesson scores higher than
the front matter alone gave it. Link text escapes the
bracket pair, the backslash, the angle brackets, the emphasis and strikethrough delimiters,
the ampersand and the backtick, so `__init__.py` reads as written rather than as a bold
`init`.

**A sink outside the checkout is single-machine, by design.** A relative `path` is
recorded in the ledger relative to `--root`, so it means the same file in every clone. An
absolute or `~` path is recorded as written, and it names a file on the machine that wrote
it and nowhere else: the file never enters the checkout, so it never reaches the pull
request, a teammate's clone or a CI runner. (The run ledger is not shared either — it lives
under `.keel/state/`, which keel's scaffolded `.keel/.gitignore` ignores.) keel says so rather than
pretending otherwise: the capture block records `artifact_scope: repository | machine`
beside `artifact`, `keel capture-verify` reports a **note** (`applied-elsewhere`, never a
finding) for a `machine`-scoped artifact instead of the `applied-without-artifact` finding
reserved for a file that is genuinely missing, and the duplicate-reuse never hands a later
run a path only one host can read. A record written before that field existed is read from
the path's own shape, so nothing already in a ledger changes meaning (#1185).

**One directory, two readers.** The sink is a plain Markdown folder, so the same files serve
a knowledge-graph builder and a note vault. graphify ingests the directory as documents: it
draws reference edges between the Markdown documents it can link, and a link whose target
is a code file counts as text — its semantic pass reads the whole file, front matter
included, so the path reaches it either way and the link is for the readers that follow
links. Obsidian opens a folder as a vault, shows the front matter as properties and
draws the links in its graph view, on three conditions. The vault root must be the
repository root or a directory above it, so an in-repo sink's relative links stay inside
the vault. The sink must not sit under a dot-prefixed folder: vanilla Obsidian neither
shows nor indexes one, so the default `.keel/learning/` is invisible to it — point `path`
at a visible directory such as `docs/learnings/`, or install a community plugin that
indexes hidden folders. And *Show all file types* (the setting formerly named *Detect all
file extensions*, under *Files and links*) must be on, so a `.py` or `.yaml` target is
indexed and the edge resolves — without it the link still renders, as an unresolved node —
and such a target is an attachment in the graph view, drawn only while its *Attachments*
filter is on. keel writes no `.obsidian/` folder and no wikilinks (the #1154 contract), so
nothing in the vault is keel-specific.

Three behaviours worth knowing:

- **The path becomes `capture.artifact`.** That field is what makes an `applied` capture
  provable rather than asserted — `keel capture-verify` reports `applied` with no
  artifact as a finding — so a project with a sink stops passing `--capture-artifact`
  by hand for a file it did not write.
- **A `duplicate` learning decision writes nothing**, and records the earlier run's
  file as its artifact. That is the fingerprint dedupe doing its job — but the run still
  claims `applied`, and `applied` with no artifact is a finding, so the record points at
  the file the run it duplicates wrote. Only when that path still resolves: a record can
  name a file since deleted, or one written on another machine into a shared folder this
  checkout cannot see, and an artifact that resolves to nothing is worse than none.
- **A sink that cannot be written is fail-soft**, like every other capture failure: the
  record becomes `skipped:capability-unavailable` and the merge is untouched.

**keel writes the file; `keel capture-land` commits it.** With a relative `path` the
file lands in the working tree, and an uncommitted one is invisible to the next
worktree (s2 cuts it from `origin/<base_branch>`) and discarded by every CI runner.
The capture contract says which case you are in: `durable_artifacts.commit_required`
is true exactly when the path is inside the repository, and
`durable_artifacts.land_command` then names the command that lands it.

**An in-repo sink is durable, and the lesson merges with the work (#1203).** At s10, before
the evidence gate, the ship runs
`keel capture-land <project.yaml> --root . --pr <N> --onto <branch> --write`, which writes the
lesson and commits it onto the **pull request's own branch** as its last commit. It records
nothing: s11 appends the capture after the merge, naming that file with `--capture-artifact`,
so a merge that fails leaves no `applied` claim behind. The squash carries it into
`base_branch` together with the work it describes — so it cannot be forgotten, because there
is no second thing to merge, and it never pushes to the base branch, so branch protection
never sees it. The command builds its commit with plumbing and never checks a branch out:
s2, `overnight` and `swarm` all run inside a worktree while the primary checkout holds
`base_branch`, so `git switch <base>` there fails with *already used by worktree*. See
[`cli.md`](cli.md) for the statuses and exit codes.

**The review still holds for the head the landing produces.** Every review verdict and the
gates-pass are pinned to a head, and the landing moves it by one commit. `keel evidence-verify`
and `keel merge` therefore accept a pin for head **H** on head **H′** exactly when every
commit between them has one parent, carries the `keel.capture-land.v1` marker line, and
differs from its parent by **exactly one path inside this sink**. Any other commit
invalidates the pins as it always did — so nothing but the landing may be added to a pull
request after review. The exemption only exists for a project whose sink is inside the
repository with capture enabled; for any other project a marker and a path grant nothing.

**Why not a direct push to the base branch.** That was the first shape (#1163), and a base
branch that requires pull requests refuses it — measured against this repository's `main` on
2026-09-16: *GH006: Protected branch update failed … Changes must be made through a pull
request … 13 of 13 required status checks are expected.* `capture-land` without `--onto`
still does that, and still reports such a refusal as `failed` with the server's reason, not
retried.

**The command removes the untracked copy it landed.** git will not pull over an untracked
file even when it is byte-identical to the one arriving — measured — so a lesson left in the
working tree after landing would stop the next `git pull` there. The copy is removed only
when its bytes equal the committed blob; one edited after it was written is kept, and a file
the checkout tracks is never removed.

**A path outside the checkout needs no landing step, and is durable on the machine
that wrote it, and only
there.** The recorded `capture.artifact` is that machine's absolute path, and the file
never enters the repository — so a teammate's clone or a CI runner has no such file, and
a run there cannot find it or dedupe against it. (The record itself stays on the machine
too: the run ledger lives under the gitignored `.keel/state/`.)
An in-repo sink has no such problem: the path in the record is repo-relative and the
file reaches the base branch in the same squash as the work, which is why it is the better
default of the two.

The default `.keel/learning/` is **not** runtime-ignored. Everything else keel writes
under `.keel/` is disposable per-run state; learnings are the exception, because a
learning git throws away is one the read path can never find.

#### `policy_pack.capture.learning.source`

The read side of capture. Where the **implement** and **review** briefs look for
lessons this project already recorded, so an agent implementing issue N is shown that
issue N-40 hit the same trap.

```yaml
policy_pack:
  name: my-project
  capture:
    learning:
      source:
        - ".keel/learning"
        - "~/knowledge/shared/learnings"
```

| | |
|---|---|
| type | string, or a list of strings |
| default | the `sink`'s `path`, else `.keel/learning` |
| placeholders | `{owner}`, `{repo}`, `{base_branch}` |

**Unset is the useful default.** A project that turned the sink on already has exactly
one place its learnings live, and a second setting to keep in step with the first is a
second setting to get wrong. A list reads several directories — a repo-local folder plus
a shared cross-project one — and the results are ranked together, so a shared folder's
best lesson can outrank a weak local one.

The placeholder set is closed and validated when the config is read, like the sink's.
It is **smaller** than the sink's on purpose: `{pr}`, `{date}` and `{slug}` name one
document, and a directory naming a single PR would retrieve that PR's lesson and nothing
else. A sink path that uses one of them still works as a *sink*; as a default source it
is skipped rather than read as a folder literally called `{pr}`.

Before implementation, `keel plan --command ship --json` retrieves using the issue
title, labels and repeatable `--declared-file PATH` arguments. Supply expected
repo-relative paths even when no edits exist yet. The adapter carries the resulting
`learnings.section` into both briefs. YAML block and flow lists are accepted in
front matter; ordinary prose such as `Issue: a duplicate marker blocks the merge`
remains searchable.

**How a file is ranked.** A file with `keel.learning.v1` front matter is matched
*exactly* on the `labels` and `changed_files` it declares, and **a declaration outranks
any amount of prose**: a lesson naming `src/keel/ledger.py` is about a task touching
`src/keel/ledger.py`, while one that merely says "ledger" eight times is worded like it.
Text only orders files that declare the same number of matches — added into one total, a
wordy rival overtook the declaring file on any query longer than a word or two.

Text matching needs **two distinct query words**, not a point total. One is a
coincidence — "keel" appears in every learning this repository writes — and repetition
does not make it less of one, which is what a point floor could not express: at four
points a single word said four times passed while a genuine three-word match in a short
handwritten note did not. keel's own section headings are subtracted before counting, or
an issue titled *"What changed in the merge window"* would match every document this
sink has ever written.

A file with no front matter is plain Markdown and ranks on its text alone, so learnings
keel wrote and learnings a person wrote both reach a brief.

**Only files that really live in the directory are read.** A lesson is text a brief quotes
to an agent, and a symlink in the directory — `.keel/learning/x.md -> ~/.aws/credentials` —
would make whatever it points at into one. A file whose real path is outside the directory
is skipped; a link to another lesson in the same directory, or a directory reached through
a link, still reads (#1219).

At most five reach a brief, under a fixed **Relevant past learnings** heading, each as a
title, one line and a path. The rendered section is capped so a brief cannot become an
unbounded prompt.

**No learnings means no section.** Not an empty heading, not a note that none were
found — a project with an absent or empty directory gets exactly the brief it got before
this existed, and pays one `is_dir()` for it. What *was* retrieved is recorded on the run
ledger as `capture.retrieved`, a list of fingerprints, so a later run can tell a lesson
nobody had from one that was put in front of the implementer and still not applied.

### `policy_pack.risk_rules`

Array of high-risk policy rules. Each entry requires:

| field | type | required | used for |
|---|---|---|---|
| `id` | string | ✅ | stable name shown in plans and review context |
| `paths` | string[] | ✅ | path globs that activate the rule |
| `required_gates` | string[] | | extra gate names expected for matching changes |
| `review_additions` | string[] | | project-specific review checklist text |
| `review.additions` | string[] | | recurring failure shapes, passed verbatim into every s7 reviewer's brief |
| `review.required_sections` | string[] | | sections a review body must contain |
| `docs_required` | boolean | | whether matching changes must update docs |

Use `risk_rules` for project-owned elevated scrutiny beyond generic `tier3_globs`.

### `policy_pack.blocker_rules`

The deterministic blocker ruleset consumed by [`keel guard`](cli.md) and validated by
`keel merge --hotfix --blocker-rule <id>`. Blocker promotion is what unlocks the
night-window bypass at s10, so it is a verifiable function of the issue's title and labels
rather than agent judgment (audit GAP-11). Each entry requires:

| field | type | required | used for |
|---|---|---|---|
| `id` | string | ✅ | stable rule id reported by `keel guard` and passed to `keel merge --blocker-rule` |
| `kind` | `label` \| `title-regex` | ✅ | how the rule matches the issue |
| `labels` | string[] | for `label` | label names that fire the rule (case-insensitive exact match) |
| `pattern` | string | for `title-regex` | regex matched against the issue title (case-insensitive) |

When `blocker_rules` is **absent or empty**, the built-in defaults apply (back-compatible):
`blocker-label`, `hotfix-label`, `security-label` (labels `blocker`/`hotfix`/`security`) and
`blocker-title-regex` (`\b(?:hotfix|security|blocker)\b`). A malformed configured rule
(missing `id`/`kind`, duplicate id, empty `labels`, or an invalid `pattern`) is rejected
fail-closed so a typo can't silently widen or narrow the bypass surface.

```yaml
policy_pack:
  name: my-project
  blocker_rules:
    - id: p0-label
      kind: label
      labels: ["P0", "incident"]
    - id: urgent-title
      kind: title-regex
      pattern: '\b(?:hotfix|outage|sev1)\b'
```

### `policy_pack.test_groups`

Map from test group name to a test command contract. Each group requires `command`.

| field | type | required | used for |
|---|---|---|---|
| `command` | string | ✅ | runnable project test/audit command |
| `paths` | string[] | | path selectors that make the group relevant |
| `test_paths` | string[] | | where this group's **tests** live, when that differs from `paths`. Read by the [`implement_mode: tdd`](#implement_mode) `tdd-order` gate |
| `reports` | string[] | | report paths or destinations produced by the command |
| `required_capabilities` | string[] | | capabilities needed before the command can run |
| `optional_capabilities` | string[] | | capabilities that may degrade when unavailable |

Commands such as ship, coverage, deps-audit, and flake-audit can surface these groups in
plans and test guidance.

### `policy_pack.docs`

Documentation policy used by docs gates and reviewers.

| field | type | used for |
|---|---|---|
| `required_paths` | string[] | docs surfaces expected when behavior or contracts change |
| `allow_none_reasons` | string[] | approved reasons for `Docs Impact: none` |
| `impact_required` | boolean | whether PR bodies must state docs impact |

### `policy_pack.health_providers`

Map from health provider name to metadata used by reporting commands such as `morning`.
Each provider requires `kind`.

| field | type | required | used for |
|---|---|---|---|
| `kind` | string | ✅ | provider type, for example `github-checks` or `project-command` |
| `command` | string | | project command to execute when the provider is command-backed |
| `reports` | string[] | | report sources or destinations |
| `required_capabilities` | string[] | | hard runtime requirements |
| `optional_capabilities` | string[] | | degraded-but-allowed runtime requirements |

### `policy_pack.scan`

Project-owned scan scope for `regression` and `review-all-day`.

| field | type | used for |
|---|---|---|
| `areas` | map name→string[] | module/path fan-out groups for scan reviewers; also the scope of an `area:<name>` issue label in a swarm plan |
| `active_branch_patterns` | string[] | branch globs considered active work during time-window scans |
| `issue_labels` | map command→string[] | labels for issues opened by scan commands |
| `near_text_similarity` | number 0..1 | deterministic duplicate-finding threshold |
| `batch_threshold` | integer ≥ 1 | commit count threshold before batch/fan-out behavior |
| `large_diff_max_bytes` | integer ≥ 1 | max diff bytes before file-boundary truncation |

These three bounds were declared in the schema from the start but only became *enforced*
when `jsonschema_min` gained `minimum` / `maximum` support. A config carrying a
meaningless value (`batch_threshold: 0`, `near_text_similarity: 42`) loaded silently
before and now fails `keel validate`.

### `policy_pack.command_routing`

Compatibility map for older project command declarations. Prefer `project_commands` for
new configs. Each command entry may include:

| field | type | used for |
|---|---|---|
| `command` | string | project command path or invocation |
| `description` | string | human-facing description shown in command lists |
| `agent_role` | string | role used for implementer selection |
| `paths` | string[] | path selectors for relevance |
| `required_capabilities` | string[] | hard runtime requirements |
| `optional_capabilities` | string[] | degraded runtime requirements |
| `side_effects` | string[] | declared writes, pushes, reports, or external effects |
| `dry_run_safe` | boolean | whether the command can run during dry-run contexts |

### `policy_pack.project_commands`

Preferred map for project-provided commands that Keel should preserve without owning their
bodies. The subfields are the same as `command_routing`. `keel project-commands` lists
these commands, and `keel plan --command <name> --json` emits their structured contract.

### `policy_pack.workflow_policies`

Map from Keel command name to command-specific workflow behavior. This keeps compatibility
semantics explicit without forking packaged adapters.

Supported sub-objects:

| field | type | used for |
|---|---|---|
| `posting_mode` | `inline` \| `summary` | default review/comment posting mode |
| `posting_owner` | `orchestrator` \| `reviewer` | who owns GitHub writes |
| `reviewer_isolation` | object | reviewer no-cross-reading and codename policy |
| `inputs` | map string→boolean | supported command input behavior |
| `ci` | map string→boolean | CI recheck and degradation behavior |
| `review` | map string→boolean | review fan-out and summary behavior |
| `fix_loop` | map string→boolean/integer/string | fix-loop enablement and budget |
| `completion` | map string→boolean/string/null | marker, merge, approval, or summary behavior |

`reviewer_isolation` supports:

| field | type | used for |
|---|---|---|
| `shared_with_ship` | boolean | whether the policy mirrors ship reviewer isolation |
| `codename_prefix` | string | stable prefix for reviewer codenames |
| `no_cross_reading` | boolean | whether reviewers must avoid reading each other's comments |

### `policy_pack.reports`

Map from report name to a path, destination, or issue prefix. Commands such as `morning`,
`overnight`, `wrap`, and `ship` use report destinations to avoid inventing
project-specific files.

### `policy_pack.review`

Project-owned review policy.

| field | type | used for |
|---|---|---|
| `additions` | string[] | extra reviewer rubric items |
| `required_sections` | string[] | PR/review body sections that must be present |

`risk_rules[]` entries require `id` and `paths`. `test_groups.*` entries require
`command`. `health_providers.*` entries require `kind`. These required fields are
validated by the bundled schema.

`health_providers` are used by reporting commands such as `keel morning`. Core reads their
metadata and declared capabilities, but provider execution remains project-owned. If a
provider only has optional capabilities and those capabilities are unavailable, morning
marks that provider `unavailable` instead of treating the missing signal as success.
`reports` can declare destinations such as `morning`, `priorities`, or `deferrals`; the
`deferrals` entry is the shared queue contract surfaced by ship, overnight, wrap, and
morning adapters.
`wrap` reads `session` or `wrap` report destinations for recap output. `overnight` reads
`overnight`, `morning`, and `session` destinations to choose the night report or day
session report path. Missing report destinations degrade as unconfigured in preflight
output; core does not invent project-specific paths.

`run_ledger` is the optional structured run-history path. When absent, keel uses
`.keel/state/run-ledger.jsonl`. When present, `keel plan --json`, `keel ship --json`,
`keel ledger`, `morning`, `wrap`, and overnight contracts all resolve the same path.
The file is JSONL with schema `keel.run-ledger.v1`; missing files are treated as empty
history, while malformed records are errors.
The configured path must be relative and must resolve inside the project root; absolute
paths and `..` escapes are rejected before any parent directory is created.

`checkpoint` is the optional resumable-run state path. When absent, keel uses
`.keel/state/checkpoint.json`. When present, `keel plan --json`, `keel checkpoint`,
`keel resume`, and work-owning adapter contracts all resolve the same path. The file is
a single JSON record with schema `keel.checkpoint.v1`; missing files mean there is no
active resumable run, while malformed records are errors.
The configured path follows the same safety rule as `run_ledger`: it must be relative and
resolve inside the project root.

`scan` is used by `keel regression` and `keel review-all-day`. Core owns the generic
scan-and-file contract, while projects own the module list, active work branch patterns,
issue labels, and thresholds:

```yaml
policy_pack:
  name: example
  scan:
    areas:
      app: ["app/**"]
      service: ["service/**"]
      workflows: [".github/workflows/**"]
    active_branch_patterns: ["feature/**", "fix/**", "chore/**"]
    issue_labels:
      regression: ["type:bug", "source:regression-scan"]
      review-all-day: ["type:bug", "source:review-all-day"]
    near_text_similarity: 0.6
    batch_threshold: 5
    large_diff_max_bytes: 200000
```

`areas` drives regression fan-out and remains project-specific. The swarm commands read it
too: an issue labelled `area:<name>` whose body declares no `Scope:` is planned over that
area's globs ([swarm.md](swarm.md#declaring-an-issues-scope)). `active_branch_patterns`
drives review-all-day's active branch scope. `near_text_similarity` is the deterministic
dedupe threshold. Review-all-day's issue title prefix is intentionally core-owned and fixed
as `[review-all-day] ` so issue searches and created titles stay parity-safe.

`project_commands` is the preferred place to preserve local commands that keel should not
own. Keel can list them, include them in structured command contracts, and evaluate their
declared capabilities; the command body itself remains in the project:

```yaml
policy_pack:
  name: example
  project_commands:
    device-smoke:
      command: ".keel/commands/device-smoke"
      description: "Run the project's smoke-test checklist."
      agent_role: app
      paths: ["app/**"]
      required_capabilities: [shell]
      optional_capabilities: [browser]
      side_effects: [report_write]
      dry_run_safe: false
```

`workflow_policies` preserves command-specific workflow semantics that should be explicit
project policy rather than hidden in adapter prose. It is especially useful for feedback
commands that share ship primitives but do not share ship's full lifecycle:

```yaml
policy_pack:
  name: example
  workflow_policies:
    pr-loop:
      posting_mode: summary
      posting_owner: orchestrator
      reviewer_isolation:
        shared_with_ship: true
        codename_prefix: PR-LOOP
        no_cross_reading: true
      ci:
        recheck_after_push: true
        green_required_to_exit: true
        degrade_when_logs_unavailable: true
      fix_loop:
        budget: 3
      completion:
        merge: handoff
        summary_comment: true
    review-cycle:
      posting_mode: inline
      posting_owner: reviewer
      reviewer_isolation:
        shared_with_ship: true
        codename_prefix: REVIEW-CYCLE
        no_cross_reading: true
      review:
        parallel_reviewers_within_pr: true
        severity_histogram_source_of_truth: true
      completion:
        marker: review-cycle-complete
        marker_after_summary: true
        merge: never
        formal_approval: never
```

## `gates` vs `extensions`

- **`gates`** lists which **built-in** gates run (`build` / `lint` / `jury` /
  `revert-check`). An unknown name here is an error — but not a `keel validate` one: the
  schema checks only that `gates` is a list of strings, so `gates: [build, foo]` validates
  `OK`. The name is refused where the gates are planned — `keel plan`, `keel run-gates` and
  `keel ship` exit 1 with `unknown built-in gate 'foo'` — so it still fails before any gate
  runs.
- **`extensions`** registers **project-provided** gates/steps (Lego pieces) into named
  backbone slots. They are add-only and run at their slot's step. See
  [extensions.md](extensions.md).

Keel core stays consumer-neutral: project-specific labels, path globs, commands, health
signals, and manual playbooks belong in config, extensions, or project-provided commands.
The boundary is documented in [consumer-neutrality.md](consumer-neutrality.md).

## Extension hooks

Every extension hook key maps to a list of extension file names under `extensions_dir`.
The schema currently accepts these hooks:

| hook | backbone location | typical use |
|---|---|---|
| `after:config` | after s0 config | config reports or environment preflight notes |
| `before:select` | before s1 select | queue filters or backlog guards |
| `select` | during s1 select | project-owned selection policy |
| `after:select` | after s1 select | selected-issue reporting |
| `before:branch` | before s2 branch | branch naming or worktree guards |
| `after:branch` | after s2 branch | branch metadata capture |
| `guard` | s3 guard | project-specific blockers and preflight checks |
| `before:implement` | before s4 implement | implementation briefs or setup |
| `after-implement` | after s4 implement | generated-output checks |
| `classify` | during s5 classify | extra risk classification |
| `after:classify` | after s5 classify | risk reporting |
| `before:ci` | before s6 CI | CI preflight |
| `after:ci` | after s6 CI | CI summary capture |
| `reviewers` | s7 review | additional reviewer prompts or reviewer gates |
| `after:review` | after s7 review | review summary or posting checks |
| `tester` | s8 test | manual or agentic tester guidance |
| `test` | s8 test | project-owned deterministic tests |
| `after:test` | after s8 test | test report capture |
| `before:fixloop` | before s9 fixloop | fix-loop guardrails |
| `fixloop` | during s9 fixloop | project-specific fix policy |
| `after:fixloop` | after s9 fixloop | fix-loop summary |
| `pre-merge` | before s10 merge | blocking gates that must pass before merge |
| `after:merge` | after s10 merge | post-merge verification |
| `capture` | s11 capture | knowledge/session capture |
| `post-merge` | s11 capture | compatibility hook for post-merge capture |
| `before:close` | before s12 close | issue-close preflight |
| `on-close` | during s12 close | closeout comments or labels |
| `after:close` | after s12 close | final reporting |

Blocking policy should be explicit. Use `pre-merge` for gates that must block a merge, and
document any earlier hook that can stop a live run.

## Example

```yaml
extends: keel
core_version: "^1.0"
owner: example-owner
repo: example-repo
base_branch: main
platform: example-runtime
timezone: Europe/Istanbul
merge_window: "07:00-01:30"

knobs:
  implementer_agents:
    app: app-developer
    service: service-developer
  build_gate_cmd: "./tools/build-check"
  lint_cmd: "./tools/lint-check"
  tier3_globs: ["migrations/**", "src/**/critical/**"]
  ci_workflows:
    "App CI": "src/app/**"
    "Service CI": "src/service/**"
  sot_doc: AGENTS.md
  required_capabilities: [shell]
  optional_capabilities: [gh, gh-auth]

gates: [build, lint]

extensions:
  tester: [design-parity.md]
  pre-merge: [design-parity-gate.md]
extensions_dir: .keel/extensions

policy_pack:
  name: example-service
  labels:
    status: ["status:backlog", "status:in-progress", "status:done"]
    priority: ["priority:high", "priority:medium", "priority:low"]
    role: ["app", "service"]
  status_transitions:
    start: "status:in-progress"
    done: "status:done"
  risk_rules:
    - id: data-migration
      paths: ["migrations/**"]
      required_gates: ["build", "lint", "migration-check"]
      review_additions: ["Check upgrade and rollback safety."]
      docs_required: true
  test_groups:
    app:
      command: "./tools/test-app"
      paths: ["src/app/**"]
      reports: ["reports/app-tests/"]
      required_capabilities: [shell]
  docs:
    required_paths: ["docs/**"]
    allow_none_reasons: ["No operator-facing behavior changed."]
    impact_required: true
  health_providers:
    service-health:
      kind: project-command
      command: ".keel/health/service-summary"
      optional_capabilities: [shell]
  command_routing:
    smoke:
      agent_role: app
      paths: ["src/app/**"]
      required_capabilities: [shell]
      side_effects: ["report_write"]
      dry_run_safe: true
  reports:
    morning: "reports/morning/"
  review:
    additions: ["Check the project-specific rollout notes."]
    required_sections: ["Testing", "Docs Impact"]
```

The other seed configs live in [`projects/`](../../projects/).

## Determinism

`keel.config.config_hash(config)` is a stable SHA-256 over the canonicalised config —
key order in the YAML does not affect it. Use it as a cache key.
