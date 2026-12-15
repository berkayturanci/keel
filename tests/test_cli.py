"""Unit tests for the keel CLI."""

import atexit
import contextlib
import dataclasses
import errno
import io
import itertools
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

from keel import (
    agents,
    artifacts,
    capture,
    cli,
    consent,
    evidence,
    gates,
    git,
    github_transport,
    install,
    juryavail,
    ledger,
    loop,
    model,
    runtime,
    ship,
    stepverifier,
    yaml_helper,
)
from keel import findings as fnd
from keel.runner import CommandResult

# Module-level scratch directory backing the path-returning helpers below.
# Everything written here vanishes when the process exits, so the test suite
# leaves no stray temp files behind.
_TMP = tempfile.TemporaryDirectory()
atexit.register(_TMP.cleanup)
_TMP_COUNTER = itertools.count()


PROJECTS = Path(__file__).resolve().parent.parent / "projects"
REPO_ROOT = PROJECTS.parent


#: Realistic object names for the git fakes. The wrappers validate the shape of a
#: parsed SHA (see ``git._SHA_RE``), so a placeholder like ``"tip"`` no longer
#: passes for one.
SHA_TIP = "1f2e3d4c5b6a79887766554433221100ffeeddcc"
SHA_HEAD = "0c4589650d0f129271ca84779442d1046ceb8482"


def _proc(output="", *, ok=True):
    """A fake ``run_argv`` return whose **stdout** carries ``output``.

    Parsers read ``.stdout`` alone, never the concatenated ``.output`` (#629), so a
    fake that populates only ``output`` would read back as an empty stream.
    """
    return CommandResult(ok, 0 if ok else 1, output, stdout=output)


def _trusted_comment(body):
    return {"body": body, "author_association": "MEMBER"}


def _write_json_fixture(path, value):
    Path(_write_raw(json.dumps(value))).replace(path)


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli.main(argv)
    return rc, out.getvalue(), err.getvalue()


#: Held between ``setUpModule`` and ``tearDownModule``.
_NO_REAL_JURY = None
_NO_GH_AUTH_PROBE = None
_NO_REAL_PROVIDER_PROBE = None
_NO_REAL_PR_LABELS = None

#: The provider report every ``--wizard`` test in this module sees (#1018). Two
#: providers, one of them listing a model, so the offered choices are the same on CI
#: and on a laptop with three agent CLIs installed — and so no test shells out to
#: ``claude --version`` or dials Ollama on loopback.
_WIZARD_PROBE_REPORT = {
    "schema_version": "keel.providers.v1",
    "providers": [
        {
            "name": "claude",
            "vendor": "claude",
            "transport": "cli",
            "source": "builtin",
            "available": True,
            "reason": "/usr/local/bin/claude",
            "models": [],
            "capabilities": {"tools": True, "read_only_mode": True, "model_selection": True},
        },
        {
            "name": "codex",
            "vendor": "codex",
            "transport": "cli",
            "source": "builtin",
            "available": False,
            "reason": "codex not found on PATH",
            "models": [],
            "capabilities": {"tools": True, "read_only_mode": True, "model_selection": True},
        },
        {
            "name": "ollama",
            "vendor": "ollama",
            "transport": "local",
            "source": "builtin",
            "available": True,
            "reason": "/usr/local/bin/ollama; 1 model(s) served locally",
            "models": ["qwen2.5-coder"],
            "capabilities": {"tools": False, "read_only_mode": False, "model_selection": True},
        },
    ],
    "registry_path": "/home/op/.keel/providers.yaml",
    "registry_present": False,
    "warnings": [],
    "errors": [],
    "available": 2,
    "total": 3,
}

#: The real ``runtime.detect``, called by the stub below with its ``run`` seam filled in.
_REAL_DETECT = runtime.detect


def _detect_without_probing_gh(root=".", **kwargs):
    """``runtime.detect`` with its one subprocess replaced by a fixed answer.

    ``detect`` shells out exactly once — ``gh auth status``, for the ``gh-auth``
    capability — and takes a ``run`` seam for precisely this. Everything else it
    reports (``shutil.which`` lookups, env flags, a write probe) is local and cheap,
    so only the seam is filled and the rest runs for real.
    """
    kwargs.setdefault("run", lambda *_a, **_kw: _proc("gh auth status not probed", ok=False))
    return _REAL_DETECT(root, **kwargs)


#: A `jury` binary that is present and answers. The panel's *seats* still come from
#: `_WIZARD_PROBE_REPORT` above; this only settles the question the runner probe asks,
#: which is whether the command s7 dispatches exists at all.
_RUNNER = juryavail.Runner(True, "/usr/bin/jury (stubbed for this module)")


def setUpModule():
    """Keep this module off the two external CLIs the code under test can reach.

    **jury.** ``ship`` and ``run-gates`` run the ``jury`` built-in for real, so any
    test here that produces a **non-empty** diff with ``jury`` in ``gates:`` shells out
    to the CLI whenever it happens to be on PATH. CI never installs it, so such a test
    is instant and green there and, on a developer machine, spends ~85 s running a
    billed cross-vendor review of a throwaway diff — and fails outright if that review
    returns anything blocking, because ``ship`` exits 1 on a blocking verdict.

    **gh auth.** Eight-plus CLI commands call ``runtime.detect``, which probes
    ``gh auth status`` for the ``gh-auth`` capability. Driving those commands through
    ``cli.main`` ran the probe **111 times** in one pass of this module. On a machine
    with an authenticated ``gh`` each probe validates the token against the API, which
    was ~55 s of the module's ~65 s runtime — 85 % of it, spent on 111 requests that
    tell the tests nothing.

    Both stubs report the state CI actually runs in — no ``jury`` installed, and no
    ``GH_TOKEN``, so the probe fails there too — which is why nothing had to change to
    accommodate them. Each CLI's own behaviour is covered where it belongs:
    ``tests/test_jury.py`` and ``tests/test_runtime.py`` both drive the real functions
    through their injection seams.
    """
    global _NO_REAL_JURY, _NO_GH_AUTH_PROBE, _NO_REAL_PROVIDER_PROBE, _NO_REAL_JURY_RUNNER
    global _NO_REAL_PR_LABELS, _NO_REAL_PR_BASE, _NO_REAL_PR_HEAD
    _NO_REAL_JURY = patch("keel.jury.available", return_value=False)
    _NO_REAL_JURY.start()
    _NO_GH_AUTH_PROBE = patch("keel.runtime.detect", _detect_without_probing_gh)
    _NO_GH_AUTH_PROBE.start()
    _NO_REAL_PROVIDER_PROBE = patch(
        "keel.providerprobe.collect", lambda *_a, **_kw: dict(_WIZARD_PROBE_REPORT)
    )
    _NO_REAL_PROVIDER_PROBE.start()
    # Stubbing `collect` alone is not enough any more. Since #1066 the panel probe
    # also runs the `jury` binary, so a bench resolved here depended on whether this
    # machine happens to have one: `jury` present resolved the panel, a bare runner
    # resolved the fallback bench. That is a test reading its host rather than its
    # subject, and it failed on CI while passing on a workstation.
    _NO_REAL_JURY_RUNNER = patch("keel.providerprobe.probe_jury_runner", lambda **_kw: _RUNNER)
    _NO_REAL_JURY_RUNNER.start()
    # `ship --pr N` reads the PR's labels (#1504), base branch (#1585), and head OID
    # (#1589). `None` is "gh could not be asked" — what a hermetic runner reports —
    # so no test here reaches the real GitHub by accident.
    _NO_REAL_PR_LABELS = patch("keel.github.pr_labels", lambda *_a, **_kw: None)
    _NO_REAL_PR_LABELS.start()
    _NO_REAL_PR_BASE = patch("keel.github.pr_base_ref_name", lambda *_a, **_kw: None)
    _NO_REAL_PR_BASE.start()
    _NO_REAL_PR_HEAD = patch("keel.github.pr_head_ref_oid", lambda *_a, **_kw: None)
    _NO_REAL_PR_HEAD.start()


def tearDownModule():
    _NO_REAL_PR_HEAD.stop()
    _NO_REAL_PR_BASE.stop()
    _NO_REAL_PR_LABELS.stop()
    _NO_REAL_JURY_RUNNER.stop()
    _NO_REAL_PROVIDER_PROBE.stop()
    _NO_GH_AUTH_PROBE.stop()
    _NO_REAL_JURY.stop()


class TestVersion(unittest.TestCase):
    def test_version_subcommand(self):
        rc, out, _ = run(["version"])
        self.assertEqual(rc, 0)
        self.assertIn("keel", out)


class TestNoCommand(unittest.TestCase):
    def test_prints_help_and_returns_2(self):
        rc, out, _ = run([])
        self.assertEqual(rc, 2)
        self.assertIn("usage", out.lower())


class TestValidate(unittest.TestCase):
    def test_valid_configs(self):
        rc, out, _ = run(
            ["validate", str(PROJECTS / "keel.yaml"), str(PROJECTS / "example-android.yaml")]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out.count("OK"), 2)

    def test_missing_file(self):
        rc, out, _ = run(["validate", str(PROJECTS / "nope.yaml")])
        self.assertEqual(rc, 1)
        self.assertIn("MISSING", out)

    def test_invalid_config(self):
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            f.write("extends: keel\n")  # missing required keys
            bad = f.name
        self.addCleanup(os.unlink, bad)
        rc, out, _ = run(["validate", bad])
        self.assertEqual(rc, 1)
        self.assertIn("INVALID", out)

    def test_a_merge_window_with_no_timezone_is_invalid(self):
        # #1076: this printed OK, and `assess` then reported the window open at every
        # hour — the night no-merge window, silently defeated by a missing key.
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            f.write(
                "extends: keel\ncore_version: '^1.0'\nbase_branch: main\n"
                "merge_window: '00:00-00:01'\nknobs:\n  build_gate_cmd: 'true'\n"
            )
            bad = f.name
        self.addCleanup(os.unlink, bad)
        rc, out, _ = run(["validate", bad])
        self.assertEqual(rc, 1)
        self.assertIn("INVALID", out)
        self.assertIn("$.merge_window", out)
        self.assertIn("'timezone' is not", out)

    def test_an_unevaluable_window_or_zone_is_invalid(self):
        for line, needle in (
            ("timezone: Europe/Istanbul\nmerge_window: '29:00-01:00'\n", "merge_window"),
            ("timezone: Definitely/Nowhere\nmerge_window: '07:00-01:30'\n", "$.timezone"),
        ):
            with self.subTest(line=line):
                with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
                    f.write(
                        "extends: keel\ncore_version: '^1.0'\nbase_branch: main\n"
                        f"{line}knobs:\n  build_gate_cmd: 'true'\n"
                    )
                    bad = f.name
                self.addCleanup(os.unlink, bad)
                rc, out, _ = run(["validate", bad])
                self.assertEqual(rc, 1)
                self.assertIn("INVALID", out)
                self.assertIn(needle, out)

    def test_a_zero_length_window_is_invalid(self):
        # #1091: this printed OK, and every `keel ship` then deferred at the merge gate
        # for ever — `is_merge_open` reads `opens <= now < closes`, empty when equal.
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            f.write(
                "extends: keel\ncore_version: '^1.0'\nbase_branch: main\n"
                "timezone: Etc/UTC\nmerge_window: '09:00-09:00'\n"
                "knobs:\n  build_gate_cmd: 'true'\n"
            )
            bad = f.name
        self.addCleanup(os.unlink, bad)
        rc, out, _ = run(["validate", bad])
        self.assertEqual(rc, 1)
        self.assertIn("INVALID", out)
        self.assertIn("$.merge_window", out)
        self.assertIn("never open", out)

    def test_the_windows_a_zero_length_one_is_a_typo_of_are_still_valid(self):
        # The neighbouring minute and a wrap-around window: refusing either would have
        # made the fix worse than the bug it closes.
        for spec in ("09:00-09:01", "22:00-06:00"):
            with self.subTest(window=spec):
                with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
                    f.write(
                        "extends: keel\ncore_version: '^1.0'\nbase_branch: main\n"
                        f"timezone: Etc/UTC\nmerge_window: '{spec}'\n"
                        "knobs:\n  build_gate_cmd: 'true'\n"
                    )
                    good = f.name
                self.addCleanup(os.unlink, good)
                rc, out, _ = run(["validate", good])
                self.assertEqual(rc, 0)
                self.assertIn("OK", out)

    def test_strict_extensions_missing_root(self):
        # example-flutter references extension files not present in this repo -> strict fail.
        rc, out, _ = run(
            ["validate", str(PROJECTS / "example-flutter.yaml"), "--root", str(REPO_ROOT)]
        )
        self.assertEqual(rc, 1)
        self.assertIn("extensions", out)


class TestPlan(unittest.TestCase):
    def test_plan_renders_backbone(self):
        rc, out, err = run(
            ["plan", str(PROJECTS / "example-android.yaml"), "--root", str(REPO_ROOT)]
        )
        self.assertEqual(rc, 0)
        self.assertIn("s10  merge", out)
        self.assertIn("gate: build", out)
        self.assertIn("runtime capabilities", out)

    def test_plan_json_includes_capabilities(self):
        rc, out, _ = run(
            ["plan", str(PROJECTS / "example-android.yaml"), "--root", str(REPO_ROOT), "--json"]
        )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertIn("contract", data)
        self.assertIn("capabilities", data)
        self.assertIn("github_transport", data)
        self.assertIn("plan", data)
        self.assertEqual(data["contract"]["schema_version"], "keel.command-contract.v1")
        self.assertEqual(data["contract"]["command"], "ship")
        self.assertIn("review_merge_contract", data["contract"])
        self.assertEqual(data["contract"]["capture"]["schema_version"], "keel.capture.v1")
        self.assertTrue(data["contract"]["capture"]["fail_soft"]["enabled"])
        self.assertEqual(data["contract"]["run_ledger"]["schema_version"], "keel.run-ledger.v1")
        self.assertEqual(data["contract"]["checkpoint"]["schema_version"], "keel.checkpoint.v1")
        self.assertEqual(data["contract"]["evidence"]["schema_version"], "keel.evidence.v1")
        self.assertIn("pull_request_body", data["contract"]["evidence"]["not_accepted"])

    def test_plan_json_resolves_review_jury_flags(self):
        rc, out, _ = run(
            [
                "plan",
                str(PROJECTS / "example-android.yaml"),
                "--root",
                str(REPO_ROOT),
                "--command",
                "ship",
                "--reviewers",
                "2",
                "--review-comments",
                "summary",
                "--jury",
                "--jury-advisory",
                "--json",
            ]
        )
        self.assertEqual(rc, 0)
        review = json.loads(out)["contract"]["review_merge_contract"]
        self.assertEqual(review["reviewers"]["count"], 2)
        self.assertEqual(review["reviewers"]["source"], "override")
        self.assertEqual(review["posting"]["mode"], "summary")
        self.assertEqual(review["jury"]["mode"], "advisory")

    def test_plan_json_renders_the_team_assignment(self):
        rc, out, _ = run(
            [
                "plan",
                str(PROJECTS / "keel.yaml"),
                "--root",
                str(REPO_ROOT),
                "--command",
                "ship",
                "--tier",
                "2",
                "--role",
                "core",
                "--json",
            ]
        )

        self.assertEqual(rc, 0)
        contract = json.loads(out)["contract"]
        assignment = contract["assignment"]
        self.assertTrue(assignment["configured"])
        self.assertEqual(assignment["implementer"]["kind"], "subagent")
        self.assertEqual(assignment["implementer"]["source"], "team.implement.by_role.core")
        self.assertEqual(assignment["gate"]["provider"], "agy")
        self.assertEqual([seat["provider"] for seat in assignment["reviewers"]], ["claude", "agy"])
        # One resolution, two renderings: the bench a host dispatches and the contract
        # it publishes are the same seats.
        self.assertEqual(
            contract["review_merge_contract"]["reviewers"]["slots"], assignment["reviewers"]
        )

    def test_plan_json_takes_per_run_delegate_overrides_positionally(self):
        rc, out, _ = run(
            [
                "plan",
                str(PROJECTS / "keel.yaml"),
                "--root",
                str(REPO_ROOT),
                "--command",
                "ship",
                "--tier",
                "2",
                "--delegate",
                "agy:gemini-3.8-flash",
                "--review-delegate",
                "anthropic-api",
                "--json",
            ]
        )

        self.assertEqual(rc, 0)
        assignment = json.loads(out)["contract"]["assignment"]
        self.assertEqual(assignment["implementer"]["provider"], "agy")
        self.assertEqual(assignment["implementer"]["model"], "gemini-3.8-flash")
        self.assertEqual(assignment["reviewers"][0]["provider"], "anthropic-api")
        self.assertEqual(assignment["reviewers"][0]["source"], "flag:--review-delegate")
        self.assertEqual(assignment["reviewers"][1]["provider"], "agy")

    def test_plan_json_renders_keels_own_tier_three_bench(self):
        """keel's live policy, not the reference example (#1014 lead decision).

        Three seats — the host lead, the second vendor, and a second Opus subagent —
        with `evidence_require_distinct_vendors` explicitly off, because
        `distinct_vendor_check` wants every required verdict to carry a pairwise-distinct
        vendor and that panel is anthropic + google + anthropic. The jury stays advisory
        until #1015 dispatches it from s7, so no `jury-verdict` is required.
        """
        rc, out, _ = run(
            [
                "plan",
                str(PROJECTS / "keel.yaml"),
                "--root",
                str(REPO_ROOT),
                "--command",
                "ship",
                "--tier",
                "3",
                "--json",
            ]
        )

        self.assertEqual(rc, 0)
        contract = json.loads(out)["contract"]
        reviewers = contract["review_merge_contract"]["reviewers"]
        self.assertEqual(contract["assignment"]["review_panel"], "reviewers")
        self.assertEqual(reviewers["count"], 3)
        self.assertIs(reviewers["require_distinct_vendors"], False)
        self.assertEqual(
            [seat["provider"] for seat in reviewers["slots"]],
            ["claude", "agy", "subagent:opus-reviewer"],
        )
        self.assertEqual(contract["review_merge_contract"]["jury"]["mode"], "advisory")
        required = [item["id"] for item in contract["evidence"]["required"]]
        self.assertIn("review-verdict-3", required)
        self.assertNotIn("jury-verdict", required)

    def test_plan_json_exposes_evidence_requirements_from_review_flags(self):
        rc, out, _ = run(
            [
                "plan",
                str(PROJECTS / "example-android.yaml"),
                "--root",
                str(REPO_ROOT),
                "--command",
                "ship",
                "--reviewers",
                "2",
                "--jury",
                "--json",
            ]
        )
        self.assertEqual(rc, 0)
        evidence_contract = json.loads(out)["contract"]["evidence"]
        ids = [item["id"] for item in evidence_contract["required"]]
        self.assertEqual(
            ids,
            [
                "closure-comment-pr",
                "closure-comment-issue",
                "review-verdict-1",
                "review-verdict-2",
                "jury-verdict",
            ],
        )

    def test_plan_json_includes_issue_intake(self):
        body = (
            "## Problem\nAgents need issue readiness.\n\n"
            "## Deliverable\nExpose a structured intake record.\n\n"
            "## Acceptance criteria\n"
            "- Dry-run JSON includes readiness.\n"
        )
        rc, out, _ = run(
            [
                "plan",
                str(PROJECTS / "example-android.yaml"),
                "--root",
                str(REPO_ROOT),
                "--command",
                "ship",
                "--issue-title",
                "Add intake",
                "--issue-body",
                body,
                "--issue-label",
                "enhancement,workflow",
                "--json",
            ]
        )
        self.assertEqual(rc, 0)
        intake = json.loads(out)["contract"]["issue_intake"]
        self.assertEqual(intake["status"], "ready")
        self.assertTrue(intake["provided"])
        self.assertEqual(intake["ledger_record"]["readiness"], "ready")

    def test_plan_issue_intake_ignores_out_of_scope_section_heading(self):
        body = (
            "## Problem\nAgents need issue readiness.\n\n"
            "## Deliverable\nExpose a structured intake record.\n\n"
            "## Acceptance criteria\n"
            "- Dry-run JSON includes readiness.\n\n"
            "## Out of scope\n- Replacing the entire workflow engine.\n"
        )
        rc, out, _ = run(
            [
                "plan",
                str(PROJECTS / "example-android.yaml"),
                "--root",
                str(REPO_ROOT),
                "--command",
                "ship",
                "--issue-title",
                "Add intake",
                "--issue-body",
                body,
                "--json",
            ]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["contract"]["issue_intake"]["status"], "ready")

    def test_plan_json_can_expose_other_command_graph(self):
        rc, out, _ = run(
            [
                "plan",
                str(PROJECTS / "example-android.yaml"),
                "--root",
                str(REPO_ROOT),
                "--command",
                "morning",
                "--json",
            ]
        )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["contract"]["command"], "morning")
        self.assertTrue(data["contract"]["graph"])
        self.assertIn("gh", data["contract"]["optional_capabilities"])

    def test_plan_live_json_blocks_when_consent_missing(self):
        rc, out, err = run(
            [
                "plan",
                str(PROJECTS / "example-android.yaml"),
                "--root",
                str(REPO_ROOT),
                "--live",
                "--json",
                "--target",
                "issue #82",
            ]
        )
        self.assertEqual(rc, 1)
        data = json.loads(out)
        consent = data["contract"]["operator_consent"]
        self.assertEqual(consent["status"], "missing")
        self.assertTrue(consent["requires_operator_consent"])
        self.assertIn("filesystem", consent["missing_scope"])
        self.assertIn("operator consent", err)

    def test_plan_live_json_accepts_approved_scope(self):
        rc, out, _ = run(
            [
                "plan",
                str(PROJECTS / "example-android.yaml"),
                "--root",
                str(REPO_ROOT),
                "--live",
                "--json",
                "--target",
                "issue #82",
                "--approve-scope",
                "filesystem,git,github",
                "--operator",
                "tester",
            ]
        )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        consent = data["contract"]["operator_consent"]
        self.assertEqual(consent["status"], "approved")
        self.assertEqual(consent["consent_record"]["operator"], "tester")
        self.assertFalse(consent["consent_record"]["secret_values_recorded"])

    def test_plan_missing_config(self):
        rc, _, err = run(["plan", str(PROJECTS / "nope.yaml")])
        self.assertEqual(rc, 1)
        self.assertIn("no such config", err)

    def test_plan_reports_extension_problems_on_stderr(self):
        # example-flutter's extension files are not in this repo -> fail-soft warnings.
        rc, out, err = run(
            ["plan", str(PROJECTS / "example-flutter.yaml"), "--root", str(REPO_ROOT)]
        )
        self.assertEqual(rc, 0)
        self.assertIn("extension not loaded", err)

    def test_plan_invalid_config(self):
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            f.write("extends: keel\n")
            bad = f.name
        self.addCleanup(os.unlink, bad)
        rc, _, err = run(["plan", bad])
        self.assertEqual(rc, 1)
        self.assertIn("invalid keel config", err)


def _write_raw(text):
    path = Path(_TMP.name) / f"cfg-{next(_TMP_COUNTER)}.yaml"
    path.write_text(text, encoding="utf-8")
    return str(path)


def _write_config(build_cmd):
    return _write_raw(
        "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
        f"repo: tmp\ngates: [build]\nknobs:\n  build_gate_cmd: {build_cmd}\n"
    )


def _write_team_config(build_cmd):
    """A config whose `knobs.team` states the whole team (#1014)."""
    return _write_raw(
        "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
        f"repo: tmp\ngates: [build]\nknobs:\n  build_gate_cmd: {build_cmd}\n"
        "  team:\n"
        "    implement:\n"
        "      by_role:\n"
        "        core: {provider: codex}\n"
        "    gate: {provider: claude, distinct_from: implementer}\n"
        "    review:\n"
        "      by_tier:\n"
        '        "2": [{provider: claude}, {provider: codex}]\n'
        '        "3": jury\n'
        "    jury: {mode: gating, min_vendors: 2}\n"
    )


def _write_config_with_ledger(
    build_cmd,
    ledger_path="state/runs.jsonl",
    extra_policy_pack_lines: list[str] | None = None,
):
    extra = "\n".join(extra_policy_pack_lines or [])
    if extra:
        extra = f"\n{extra}\n"
    return _write_raw(
        "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
        f"repo: tmp\ngates: [build]\nknobs:\n  build_gate_cmd: {build_cmd}\n"
        "policy_pack:\n  name: tmp\n  reports:\n"
        f"    run_ledger: {ledger_path!r}\n"
        f"{extra}"
    )


def _write_config_with_checkpoint(build_cmd, checkpoint_path="state/checkpoint.json"):
    return _write_raw(
        "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
        f"repo: tmp\ngates: [build]\nknobs:\n  build_gate_cmd: {build_cmd}\n"
        "policy_pack:\n  name: tmp\n  reports:\n"
        f"    checkpoint: {checkpoint_path!r}\n"
    )


def _write_config_with_state_paths(
    build_cmd,
    ledger_path="state/runs.jsonl",
    checkpoint_path="state/checkpoint.json",
):
    return _write_raw(
        "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
        f"repo: tmp\ngates: [build]\nknobs:\n  build_gate_cmd: {build_cmd}\n"
        "policy_pack:\n  name: tmp\n  reports:\n"
        f"    run_ledger: {ledger_path!r}\n"
        f"    checkpoint: {checkpoint_path!r}\n"
    )


def _abs_state_path(name):
    """An absolute path on the current OS, forward-slashed.

    A leading-slash path like ``/tmp/x`` is absolute on POSIX but *not* on Windows
    (which needs a drive), so it would trip the "escapes the project root" branch
    there instead of "must be relative". Building the path with ``os.path.abspath``
    keeps it absolute on every OS; replacing the separator with ``/`` keeps it
    YAML-safe (single-quoted backslashes would double).
    """
    return os.path.abspath(name).replace(os.sep, "/")


class TestAutoStamp(unittest.TestCase):
    """plan/run-gates/merge auto-stamp the activity board with no agent dependence."""

    def _config(self):
        from keel import config as cfg

        return cfg.load_config(str(PROJECTS / "example-android.yaml"))

    def _rec(self, d, run_id):
        from keel import activity

        return activity.read_activity(activity.record_path(d, self._config(), run_id))

    def _put(self, d, run_id, phase, status="running", command="ship"):
        from keel import activity

        rec = activity.build_activity_record(
            command=command, run_id=run_id, phase=phase, status=status
        )
        activity.write_activity(activity.record_path(d, self._config(), run_id), rec)

    def test_writes_at_phase(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            cli._autostamp(self._config(), d, "ship", "r1", "s4", issue=4, pr=8)
            r = self._rec(d, "r1")
            self.assertEqual((r["phase"], r["issue"], r["pr"]), ("s4", 4, 8))

    def test_no_run_id(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            cli._autostamp(self._config(), d, "ship", None, "s0")
            self.assertIsNone(self._rec(d, "x"))

    def test_carries_a_verdict_when_one_is_given(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            cli._autostamp(self._config(), d, "ship", "rv", "s8", verdict="blocked")
            r = self._rec(d, "rv")
            # Position and outcome are separate facts: the run advanced to s8
            # (status stays running) and did not pass it.
            self.assertEqual((r["phase"], r["status"], r["verdict"]), ("s8", "running", "blocked"))

    def test_a_stamp_without_a_verdict_records_none_not_pass(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            cli._autostamp(self._config(), d, "ship", "rn", "s4")
            self.assertIsNone(self._rec(d, "rn")["verdict"])

    def test_unknown_command(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            cli._autostamp(self._config(), d, "nope", "r", "s0")
            self.assertIsNone(self._rec(d, "r"))

    def test_unknown_phase(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            cli._autostamp(self._config(), d, "ship", "r", "s99")
            self.assertIsNone(self._rec(d, "r"))

    def test_advances_forward(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            self._put(d, "r", "s0")
            cli._autostamp(self._config(), d, "ship", "r", "s8")
            self.assertEqual(self._rec(d, "r")["phase"], "s8")

    def test_does_not_regress(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            self._put(d, "r", "s10")
            cli._autostamp(self._config(), d, "ship", "r", "s8")  # earlier → ignored
            self.assertEqual(self._rec(d, "r")["phase"], "s10")

    def test_overwrites_when_existing_phase_off_flow(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            self._put(d, "r", "health", command="morning")  # other command's phase
            cli._autostamp(self._config(), d, "ship", "r", "s8")
            r = self._rec(d, "r")
            self.assertEqual((r["command"], r["phase"]), ("ship", "s8"))

    def test_fail_soft_on_write_error(self):
        import tempfile
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as d:
            with patch("keel.cli.activity.write_activity", side_effect=OSError("x")):
                cli._autostamp(self._config(), d, "ship", "r", "s0")  # no raise
            self.assertIsNone(self._rec(d, "r"))

    def test_stamps_merged_status(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            self._put(d, "r", "s10")  # running at merge phase
            cli._autostamp(self._config(), d, "ship", "r", "s10", status="merged")
            r = self._rec(d, "r")
            self.assertEqual((r["phase"], r["status"]), ("s10", "merged"))

    def test_merged_is_terminal(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            self._put(d, "r", "s10", status="merged")
            cli._autostamp(self._config(), d, "ship", "r", "s0")  # re-run start → ignored
            r = self._rec(d, "r")
            self.assertEqual((r["phase"], r["status"]), ("s10", "merged"))

    def test_plan_cli_stamps_the_run(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, _out, _err = run(
                [
                    "plan",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    d,
                    "--command",
                    "ship",
                    "--run-id",
                    "ship-7",
                    "--issue",
                    "7",
                ]
            )
            self.assertEqual(rc, 0)
            r = self._rec(d, "ship-7")
            self.assertEqual((r["command"], r["phase"], r["issue"]), ("ship", "s0", 7))

    def test_plan_wrapper_skips_unknown_command(self):
        import tempfile
        import types

        with tempfile.TemporaryDirectory() as d:
            args = types.SimpleNamespace(
                command_contract="nope", run_id="r", issue=None, pull_request=None, root=d
            )
            cli._plan_stamp_activity(args, self._config())
            self.assertIsNone(self._rec(d, "r"))


def _run_git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True)


#: A gate command that outlives the 1s limit these tests use, driven by this interpreter
#: rather than a `sleep` binary: `shell=True` means cmd.exe on Windows, where `sleep` only
#: resolves via Git-for-Windows happening to be on PATH. Double quotes group correctly in
#: both sh and cmd.exe.
#:
#: 5s, not longer: on Windows the child is cmd.exe and the interpreter is a *grandchild*
#: holding the inherited pipes, so subprocess's timeout path kills cmd.exe and then blocks
#: in communicate() until the orphan exits. That bounds the real cost at this value per
#: test on the Windows matrix legs; a 4s margin over the 1s limit is ample. POSIX is
#: unaffected — sh execs the command, so the killed process is the sleeper itself.
_SLOW_CMD = f'"{sys.executable}" -c "import time; time.sleep(5)"'
#: Same command as a YAML scalar. json.dumps is valid YAML and escapes correctly, so an
#: interpreter path containing an apostrophe cannot break the document.
_SLOW_CMD_YAML = json.dumps(_SLOW_CMD)


class TestRunGates(unittest.TestCase):
    def test_passing_gate(self):
        rc, out, _ = run(["run-gates", _write_config("'true'"), "--root", "."])
        self.assertEqual(rc, 0)
        self.assertIn("ok", out)
        self.assertIn("build", out)

    def test_failing_gate_blocks(self):
        rc, out, _ = run(["run-gates", _write_config("'false'"), "--root", "."])
        self.assertEqual(rc, 1)
        self.assertIn("FAIL", out)
        self.assertIn("BLOCKED", out)

    def test_the_order_gate_reads_only_the_gates_s4_can_make_green(self):
        """A red pre-merge gate must not turn tdd-order red (#1165, round-2 review).

        Under the loop a deferred pre-merge gate would otherwise re-enter through the
        order gate, which is judged, and the loop could never finish.
        """
        from keel import tdd as tdd_mod
        from keel.gates import GateOutcome, GateSpec

        specs = (
            GateSpec("build", "builtin", "test", "block"),
            GateSpec("release-check", "command", "pre-merge", "block"),
            GateSpec(tdd_mod.GATE_ID, "builtin", "test", "block"),
        )
        seen = []

        def fake_order(spec, config, root, *, gates_green):
            seen.append(gates_green)
            return GateOutcome(gate=spec.id, ok=True), None

        def runner(spec):
            return (spec.id != "release-check", [], False, False)

        with patch("keel.cli._tdd_order_outcome", side_effect=fake_order):
            outcomes, _ = cli._run_planned_gates(specs, runner, config=None, root=".")
        self.assertEqual([o.gate for o in outcomes], ["build", "release-check", tdd_mod.GATE_ID])
        self.assertEqual(seen, [True])

        def red_build(spec):
            return (spec.id != "build", [], False, False)

        with patch("keel.cli._tdd_order_outcome", side_effect=fake_order):
            cli._run_planned_gates(specs, red_build, config=None, root=".")
        self.assertEqual(seen, [True, False])

    def test_json_reports_the_plan_beside_the_outcomes(self):
        rc, out, _ = run(["run-gates", _write_config("'true'"), "--root", ".", "--json"])
        self.assertEqual(rc, 0)
        report = json.loads(out)
        self.assertEqual([g["id"] for g in report["gates"]], ["build"])
        outcome = report["gate_outcomes"][0]
        self.assertEqual(
            (outcome["gate"], outcome["ok"], outcome["on_fail"]), ("build", True, "block")
        )
        self.assertFalse(outcome["not_run"])
        self.assertFalse(report["blocked"])
        self.assertTrue(report["jury_run"])
        self.assertNotIn("  ok", out)
        rc, out, _ = run(["run-gates", _write_config("'false'"), "--root", ".", "--json"])
        self.assertEqual(rc, 1)
        self.assertTrue(json.loads(out)["blocked"])

    def test_a_failing_gate_shows_the_whole_captured_tail(self):
        """`runner._tail` keeps 20 lines; the display used to print one (#973).

        Asserted on a line that is neither the first nor the last of the output.
        "Shows more than one line" is satisfied by an off-by-one that is no
        better than the bug, and a single-line message would pass against both
        the old code and the new — so neither is the property under test.

        This is what made #972 undiagnosable: a failing `make test` reported a
        stray ResourceWarning from the tail instead of its `FAIL:` line.
        """
        script = (
            "import sys;"
            "print('first line');"
            "print('MIDDLE-MARKER: the line that actually explains it');"
            "print('last line');"
            "sys.exit(1)"
        )
        cmd = json.dumps(f'"{sys.executable}" -c "{script}"')
        rc, out, _ = run(["run-gates", _write_config(cmd), "--root", "."])

        self.assertEqual(rc, 1)
        self.assertIn("MIDDLE-MARKER", out)
        # The headline still leads, so the output stays scannable.
        self.assertIn("[major] build: build failed", out)

    def test_a_single_line_failure_is_unchanged(self):
        """The counterweight: the common case must not gain a blank line."""
        script = "import sys; print('only line'); sys.exit(1)"
        cmd = json.dumps(f'"{sys.executable}" -c "{script}"')
        rc, out, _ = run(["run-gates", _write_config(cmd), "--root", "."])

        self.assertEqual(rc, 1)
        self.assertIn("build failed (exit 1): only line", out)

    def test_ship_also_renders_a_timeout_apart_from_a_failure(self):
        # #622 must land on the ship surface too, not only run-gates.
        p = _write_raw(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
            "repo: tmp\ngates: [build]\nknobs:\n"
            f"  build_gate_cmd: {_SLOW_CMD_YAML}\n  gate_timeout_s: 1\n"
        )
        with tempfile.TemporaryDirectory() as d:
            _, out, _ = run(["ship", p, "--root", d])
        self.assertIn("TIMEOUT", out)
        self.assertNotIn("FAIL", out)

    def test_timed_out_gate_renders_apart_from_a_failure_but_still_blocks(self):
        # End-to-end proof of #622: knob -> plan_gates -> runner -> outcome -> render.
        p = _write_raw(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
            "repo: tmp\ngates: [build]\nknobs:\n"
            f"  build_gate_cmd: {_SLOW_CMD_YAML}\n  gate_timeout_s: 1\n"
        )
        rc, out, _ = run(["run-gates", p, "--root", "."])
        self.assertEqual(rc, 1)  # a timeout blocks exactly as a failure does
        self.assertIn("TIMEOUT", out)  # ...but the operator can see which it is
        self.assertIn("BLOCKED", out)
        self.assertIn("timed out after 1s", out)
        self.assertNotIn("FAIL", out)

    def test_missing_config(self):
        rc, _, err = run(["run-gates", "/no/such.yaml"])
        self.assertEqual(rc, 1)
        self.assertIn("no such config", err)

    def test_invalid_config(self):
        rc, _, err = run(["run-gates", _write_raw("extends: keel\n")])
        self.assertEqual(rc, 1)
        self.assertIn("invalid keel config", err)

    def test_unknown_builtin_gate(self):
        p = _write_raw(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
            "repo: x\ngates: [bogus]\nknobs:\n  build_gate_cmd: 'true'\n"
        )
        rc, _, err = run(["run-gates", p])
        self.assertEqual(rc, 1)
        self.assertIn("unknown built-in gate", err)

    def test_reports_extension_problem(self):
        p = _write_raw(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\nrepo: x\n"
            "gates: [build]\nknobs:\n  build_gate_cmd: 'true'\n"
            "extensions:\n  tester: [ghost.md]\nextensions_dir: .keel/extensions\n"
        )
        # A real temp directory, not "/tmp": Windows has no such path, so the
        # command failed there for a reason unrelated to extension loading (#953).
        with tempfile.TemporaryDirectory() as root:
            rc, out, err = run(["run-gates", p, "--root", root])
        self.assertEqual(rc, 0)
        self.assertIn("extension not loaded", err)


class TestPlanErrors(unittest.TestCase):
    def test_plan_unknown_builtin_gate(self):
        p = _write_raw(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
            "repo: x\ngates: [bogus]\nknobs:\n  build_gate_cmd: 'true'\n"
        )
        rc, _, err = run(["plan", p])
        self.assertEqual(rc, 1)
        self.assertIn("unknown built-in gate", err)

    def test_plan_invalid_config(self):
        rc, _, err = run(["plan", _write_raw("extends: keel\n")])
        self.assertEqual(rc, 1)
        self.assertIn("invalid keel config", err)


class TestStatePathErrors(unittest.TestCase):
    def assertFriendlyStateError(self, argv, expected):
        rc, out, err = run(argv)
        self.assertEqual(rc, 1)
        self.assertIn(expected, err)
        self.assertNotIn("Traceback", out + err)

    def test_plan_validates_configured_state_paths(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            bad_ledger = _write_config_with_state_paths(
                "'true'",
                ledger_path=_abs_state_path("runs.jsonl"),
            )
            self.assertFriendlyStateError(
                ["plan", bad_ledger, "--root", d, "--json"],
                "invalid ledger path: run ledger path must be relative",
            )

            bad_checkpoint = _write_config_with_state_paths(
                "'true'",
                checkpoint_path=_abs_state_path("checkpoint.json"),
            )
            self.assertFriendlyStateError(
                ["plan", bad_checkpoint, "--root", d, "--json"],
                "invalid checkpoint path: checkpoint path must be relative",
            )

    def test_ledger_backed_commands_report_invalid_paths_without_traceback(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_state_paths(
                "'true'",
                ledger_path=_abs_state_path("runs.jsonl"),
            )
            cases = [
                ["ledger", config, "--root", d],
                ["capture-verify", config, "--root", d, "--merged-pr", "1"],
                ["capture-reconcile", config, "--root", d, "--merged-pr", "1"],
                ["status", config, "--root", d],
                [
                    "ship",
                    config,
                    "--root",
                    d,
                    "--dry-run",
                    "--json",
                    "--capture-status",
                    "applied",
                ],
            ]
            for argv in cases:
                with self.subTest(command=argv[0]):
                    self.assertFriendlyStateError(
                        argv,
                        "invalid ledger path: run ledger path must be relative",
                    )

    def test_checkpoint_backed_commands_report_invalid_paths_without_traceback(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_state_paths(
                "'true'",
                checkpoint_path=_abs_state_path("checkpoint.json"),
            )
            cases = [
                ["checkpoint", config, "--root", d],
                ["resume", config, "--root", d],
                ["status", config, "--root", d],
            ]
            for argv in cases:
                with self.subTest(command=argv[0]):
                    self.assertFriendlyStateError(
                        argv,
                        "invalid checkpoint path: checkpoint path must be relative",
                    )


class TestWindow(unittest.TestCase):
    def test_configured(self):
        rc, out, _ = run(["window", str(PROJECTS / "example-android.yaml")])
        self.assertEqual(rc, 0)
        self.assertIn("merge window", out)
        self.assertIn("Etc/GMT-3", out)

    def test_reports_open_and_closed_from_the_configured_window(self):
        # The command previously asserted only that the words "merge window" and the
        # timezone appeared — never OPEN vs CLOSED, which is the operator's entire
        # question, so `is_open = True` was a green mutation (#633). Rather than adding
        # a `now` seam to production (an env-settable clock would be a way to walk
        # through a closed merge window), spy on the window predicate: this pins both
        # the verdict *and* the config values that reach it.
        for is_open, expected in ((True, "OPEN"), (False, "CLOSED")):
            with self.subTest(open=is_open):
                with patch("keel.cli.window.is_merge_open", return_value=is_open) as spy:
                    rc, out, _ = run(["window", str(PROJECTS / "example-android.yaml")])
                self.assertEqual(rc, 0)
                self.assertIn(expected, out)
                self.assertEqual(spy.call_args.args, ("Etc/GMT-3", "07:00-01:30"))

    def test_not_configured(self):
        p = _write_raw(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
            "knobs:\n  build_gate_cmd: 'true'\n"
        )
        rc, out, _ = run(["window", p])
        self.assertEqual(rc, 0)
        self.assertIn("no merge window", out)

    def test_missing_config(self):
        rc, _, err = run(["window", "/no/such.yaml"])
        self.assertEqual(rc, 1)
        self.assertIn("no such config", err)

    def test_invalid_config(self):
        rc, _, err = run(["window", _write_raw("extends: keel\n")])
        self.assertEqual(rc, 1)
        self.assertIn("invalid keel config", err)


class TestOneBaseRef(unittest.TestCase):
    """Every command diffs against the same base ref (#1184, follow-on of #1174).

    `_gate_runner` runs the **jury** on the diff, so a second spelling of the base ref
    means the same jury, on the same branch, at the same head, is handed different input
    depending on which command invoked it. #1174 moved `keel ship` to `origin/<base>` and
    left `keel run-gates` on the local branch; `_gather_branch_facts` was a third spelling,
    a bare remote ref with no fallback at all.
    """

    def test_it_prefers_the_remote_ref_and_falls_back_to_the_local_branch(self):
        with patch("keel.git.resolve_ref", return_value="abc1234"):
            self.assertEqual(cli._ship_base_ref("main", "."), "refs/remotes/origin/main")
        # An offline or freshly-initialised checkout has no remote-tracking ref; the
        # configured branch keeps it fail-soft rather than diffing against nothing.
        with patch("keel.git.resolve_ref", return_value=None):
            self.assertEqual(cli._ship_base_ref("main", "."), "refs/heads/main")

    def test_a_branch_or_tag_named_like_the_remote_ref_is_not_what_it_diffs_against(self):
        """Both spellings are full ref names, so nothing shadows either (git 2.x lookup order).

        `origin/main` resolves `refs/tags/origin/main` and `refs/heads/origin/main` before
        `refs/remotes/origin/main`, and `main` resolves `refs/tags/main` before the branch.
        `gh pr checkout` names a local branch after a pull request's head branch, so a
        contributor branch called `origin/main` was enough to change what the gates and
        the jury were shown. Measured against real git, not a mock of it.
        """
        with _git_tmpdir() as tmp:
            origin, wt = _land_repo(Path(tmp))
            real = _git_stdout(wt, "rev-parse", "refs/remotes/origin/main")
            (wt / "planted.py").write_text("x = 1\n", encoding="utf-8")
            _run_git(wt, "add", "planted.py")
            _run_git(wt, "commit", "-qm", "planted")
            planted = _git_stdout(wt, "rev-parse", "HEAD")
            _run_git(wt, "branch", "origin/main", planted)
            _run_git(wt, "tag", "main", planted)
            # The short names now answer with the planted commit, as git documents.
            for short in ("origin/main", "main"):
                self.assertEqual(git.rev_parse(short, cwd=str(wt)), planted, short)
            base = cli._ship_base_ref("main", str(wt))
            self.assertEqual(git.rev_parse(base, cwd=str(wt)), real)
            # Offline, with no remote-tracking ref: the branch, not the tag named like it.
            _run_git(wt, "update-ref", "-d", "refs/remotes/origin/main")
            fallback = cli._ship_base_ref("main", str(wt))
            self.assertEqual(fallback, "refs/heads/main")
            self.assertEqual(git.rev_parse(fallback, cwd=str(wt)), real)

    def test_a_missing_tracking_ref_is_not_answered_by_a_branch_named_like_it(self):
        """A full name is exact only while the ref exists (#1223), measured on real git.

        With `refs/remotes/origin/main` gone, `rev-parse refs/remotes/origin/main` falls
        back to `refs/heads/refs/remotes/origin/main` — a local branch of that literal
        name. The base ref is chosen by the exact ref, so it falls back to the branch.
        """
        with _git_tmpdir() as tmp:
            _, wt = _land_repo(Path(tmp))
            real = _git_stdout(wt, "rev-parse", "refs/heads/main")
            (wt / "planted.py").write_text("x = 1\n", encoding="utf-8")
            _run_git(wt, "add", "planted.py")
            _run_git(wt, "commit", "-qm", "planted")
            planted = _git_stdout(wt, "rev-parse", "HEAD")
            _run_git(wt, "update-ref", "-d", "refs/remotes/origin/main")
            _run_git(wt, "branch", "refs/remotes/origin/main", planted)
            # git's own fallback, which is why the exact lookup exists:
            self.assertEqual(git.rev_parse("refs/remotes/origin/main", cwd=str(wt)), planted)
            self.assertIsNone(git.resolve_ref("refs/remotes/origin/main", cwd=str(wt)))
            base = cli._ship_base_ref("main", str(wt))
            self.assertEqual(base, "refs/heads/main")
            self.assertEqual(git.rev_parse(base, cwd=str(wt)), real)

    def test_ship_and_run_gates_ask_for_the_same_ref(self):
        import tempfile

        seen: dict[str, list] = {"ship": [], "run-gates": []}

        def record(command):
            def _diff(base, head, **kwargs):
                seen[command].append((base, head))
                return ""

            return _diff

        for command in ("ship", "run-gates"):
            with (
                tempfile.TemporaryDirectory() as d,
                patch("keel.git.changed_files", return_value=[]),
                patch("keel.git.resolve_ref", return_value="abc1234"),
                patch("keel.git.diff", side_effect=record(command)),
            ):
                run([command, _write_config("'true'"), "--root", d])

        self.assertTrue(seen["ship"], "ship diffed nothing")
        self.assertTrue(seen["run-gates"], "run-gates diffed nothing")
        # The pair, not a hard-coded ref: what matters is that neither can drift from
        # the other, whichever spelling `_ship_base_ref` settles on.
        self.assertEqual(
            {base for base, _ in seen["ship"]}, {base for base, _ in seen["run-gates"]}
        )

    def test_the_local_branch_is_not_what_either_reaches_for_when_the_remote_exists(self):
        import tempfile

        bases: list[str] = []

        def _diff(base, head, **kwargs):
            bases.append(base)
            return ""

        with (
            tempfile.TemporaryDirectory() as d,
            patch("keel.git.changed_files", return_value=[]),
            patch("keel.git.resolve_ref", return_value="abc1234"),
            patch("keel.git.diff", side_effect=_diff),
        ):
            run(["run-gates", _write_config("'true'"), "--root", d])
        self.assertTrue(bases)
        # `main...HEAD` after a base merge carries the commits that merge brought in —
        # the false-positive class #1174 removed from ship and left here.
        self.assertTrue(all(base.startswith("refs/remotes/origin/") for base in bases), bases)


class TestRunGatePhaseScope(unittest.TestCase):
    """`keel run-gates --phases` (#1172).

    The s4 loop judges the guard and test phases and defers the rest — but the runner
    still *executed* a `pre-merge` Lego on every iteration, and its red result was what
    made `run-gates` exit non-zero on an otherwise green one. The recipe tolerated that
    with `|| true`, which also swallowed a genuine failure.
    """

    @staticmethod
    def _specs(mark):
        from keel.gates import GateSpec

        return (
            GateSpec("build", "command", "test", "block", run="true"),
            GateSpec(
                "release-check",
                "command",
                "pre-merge",
                "block",
                run=f"sh -c 'echo ran >> {mark}; exit 1'",
            ),
        )

    def test_a_gate_outside_the_scope_is_reported_not_run_and_never_executed(self):
        with tempfile.TemporaryDirectory() as d:
            mark = str(Path(d) / "ran")
            from keel import gates

            specs = self._specs(mark)
            outcomes = gates.run_gates(
                specs,
                cli._gate_runner(d, "", run_jury=False, phases=frozenset({"guard", "test"})),
            )
            by_id = {o.gate: o for o in outcomes}
            self.assertTrue(by_id["build"].ok)
            self.assertFalse(by_id["build"].not_run)
            # Reported, with its severity, exactly as `--defer-jury` reports the jury.
            self.assertTrue(by_id["release-check"].not_run)
            self.assertTrue(by_id["release-check"].ok)
            self.assertEqual(by_id["release-check"].on_fail, "block")
            self.assertFalse(Path(mark).exists(), "the pre-merge command was executed")

    def test_without_a_scope_every_planned_phase_still_runs(self):
        # s8 is unscoped, and this change does not touch it.
        with tempfile.TemporaryDirectory() as d:
            mark = str(Path(d) / "ran")
            from keel import gates

            outcomes = gates.run_gates(self._specs(mark), cli._gate_runner(d, "", run_jury=False))
            release = {o.gate: o for o in outcomes}["release-check"]
            self.assertFalse(release.not_run)
            self.assertFalse(release.ok)
            self.assertTrue(Path(mark).exists())

    def test_the_tdd_order_gate_honours_the_scope_too(self):
        """It is evaluated outside the runner, so the scope has to reach it separately.

        `split_deferred` pulls `tdd-order` out and `_run_planned_gates` evaluates it
        directly, which meant a scope excluding its phase still ran it — the one gate
        `--phases` did not cover.
        """
        from keel import config as project_config
        from keel.gates import GateSpec

        with tempfile.TemporaryDirectory() as d:
            config = project_config.load_config(_write_config("'true'"))
            specs = (
                GateSpec("build", "command", "test", "block", run="true"),
                GateSpec("tdd-order", "builtin", "test", "block"),
            )
            outcomes, result = cli._run_planned_gates(
                specs,
                cli._gate_runner(d, "", run_jury=False, phases=frozenset({"guard"})),
                config=config,
                root=d,
                phases=frozenset({"guard"}),
            )
            order = {o.gate: o for o in outcomes}["tdd-order"]
            self.assertTrue(order.not_run)
            self.assertIsNone(result)

    def test_an_unknown_phase_is_refused_rather_than_scoping_to_nothing(self):
        # A typo that matched nothing would report every gate not_run and exit 0 — a green
        # answer from a run that checked nothing.
        for value in ("guard,typo", "", "  ", "premerge"):
            with self.subTest(value=value):
                self.assertIs(cli._run_gate_phases(value), cli._PHASE_SCOPE_INVALID)
        self.assertIsNone(cli._run_gate_phases(None))
        self.assertEqual(cli._run_gate_phases("guard, test"), frozenset({"guard", "test"}))

    def test_the_cli_exits_two_on_an_unknown_phase(self):
        with tempfile.TemporaryDirectory() as d:
            rc, _, err = run(
                ["run-gates", _write_config("'true'"), "--root", d, "--phases", "guard,typo"]
            )
        self.assertEqual(rc, 2)
        self.assertIn("--phases", err)


class TestShipWizard(unittest.TestCase):
    """`keel ship --wizard` end to end through the CLI (#1018)."""

    def test_recorded_answers_rewrite_the_resolved_flags(self):
        import tempfile

        with (
            tempfile.TemporaryDirectory() as d,
            patch("keel.git.changed_files", return_value=[]),
            patch("keel.git.diff", return_value=""),
        ):
            rc, out, err = run(
                [
                    "ship",
                    _write_config("'true'"),
                    "--root",
                    d,
                    "--wizard",
                    "--wizard-answer",
                    "mode=customize;implement.provider=ollama;review=claude",
                ]
            )
        self.assertEqual(rc, 0, err)
        self.assertIn("keel ship --wizard — resolved", out)
        self.assertIn("--delegate ollama", out)
        # The wizard's answers reach the resolved assignment, not just the echo.
        self.assertIn("ollama", out)

    def test_the_wizard_never_offers_a_provider_the_probe_did_not_find(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, _, err = run(
                [
                    "ship",
                    _write_config("'true'"),
                    "--root",
                    d,
                    "--wizard",
                    "--wizard-answer",
                    "mode=customize;implement.provider=codex",
                ]
            )
        self.assertEqual(rc, 1)
        self.assertIn("'codex' is not on offer here", err)

    def test_a_malformed_answer_stops_the_run_before_any_gate(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, _, err = run(
                ["ship", _write_config("'true'"), "--root", d, "--wizard", "--wizard-answer", "x"]
            )
        self.assertEqual(rc, 1)
        self.assertIn("is not KEY=VALUE", err)

    def test_work_block_takes_the_same_wizard(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, err = run(
                [
                    "work-block",
                    _write_config("'true'"),
                    "--root",
                    d,
                    "--wizard",
                    "--wizard-answer",
                    "mode=customize;review=claude",
                ]
            )
        self.assertEqual(rc, 0, err)
        self.assertIn("keel work-block --wizard — resolved", out)
        self.assertIn("--review-delegate claude", out)

    def test_work_block_fails_closed_on_a_malformed_answer(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, _, err = run(
                [
                    "work-block",
                    _write_config("'true'"),
                    "--root",
                    d,
                    "--wizard",
                    "--wizard-answer",
                    "x",
                ]
            )
        self.assertEqual(rc, 1)
        self.assertIn("is not KEY=VALUE", err)


class TestShip(unittest.TestCase):
    def test_ship_prefers_fetched_remote_base_for_changed_files(self):
        """A stale local base must not make imported merge commits part of the ledger."""
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            with (
                patch("keel.git.resolve_ref", return_value="a" * 40) as resolve_ref,
                patch("keel.git.changed_files", return_value=["src/keel/cli.py"]) as changed,
                patch("keel.git.diff", return_value=""),
            ):
                rc, out, _ = run(["ship", _write_config("'true'"), "--root", d, "--json"])

        self.assertEqual(rc, 0)
        resolve_ref.assert_called_once_with("refs/remotes/origin/main", cwd=d)
        changed.assert_called_once_with("refs/remotes/origin/main", "HEAD", cwd=d)
        payload = json.loads(out)
        self.assertEqual(payload["result"]["changed_files"], ["src/keel/cli.py"])

    def test_clean_merges(self):
        import tempfile

        with (
            tempfile.TemporaryDirectory() as d,
            patch("keel.git.changed_files", return_value=[]),
            patch("keel.git.diff", return_value=""),
        ):
            rc, out, _ = run(["ship", _write_config("'true'"), "--root", d])
        self.assertEqual(rc, 0)
        self.assertIn("keel ship", out)
        self.assertIn("TIER-2", out)  # empty changeset -> default tier
        self.assertIn("DECISION", out.upper())
        self.assertIn("MERGE", out)
        self.assertIn("github        :", out)

    def test_ship_without_explicit_head_sha_runs_jury_in_isolated_checkout(self):
        from keel import jury as jury_mod

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _run_git(root, "init", "-b", "main")
            _run_git(root, "config", "user.email", "test@example.com")
            _run_git(root, "config", "user.name", "Test User")
            (root / "README.md").write_text("base\n", encoding="utf-8")
            _run_git(root, "add", "README.md")
            _run_git(root, "commit", "-m", "base")
            _run_git(root, "checkout", "-b", "feature")
            (root / "app.py").write_text("print('hi')\n", encoding="utf-8")
            _run_git(root, "add", "app.py")
            _run_git(root, "commit", "-m", "add app")
            first_head = git.rev_parse("HEAD", cwd=d)
            self.assertIsNotNone(first_head)

            (root / "later.py").write_text("print('later')\n", encoding="utf-8")
            _run_git(root, "add", "later.py")
            _run_git(root, "commit", "-m", "add later")

            config = _write_raw(
                "extends: keel\ncore_version: '^0.1'\nbase_branch: main\nrepo: tmp\n"
                "gates: [build, jury]\nknobs:\n  build_gate_cmd: 'true'\n"
            )
            observed_jury_cwds: list[str] = []
            observed_checkout_files: list[tuple[bool, bool]] = []
            observed_diffs: list[str] = []

            def fake_jury_run_argv(argv, *, cwd=None, timeout=None, **_kw):
                if "--version" in argv:
                    return CommandResult(True, 0, "jury 1.0", stdout="jury 1.0")
                observed_jury_cwds.append(str(cwd))
                observed_checkout_files.append(
                    ((Path(cwd) / "app.py").exists(), (Path(cwd) / "later.py").exists())
                )
                diff_idx = argv.index("--diff-file") + 1
                observed_diffs.append(Path(argv[diff_idx]).read_text(encoding="utf-8"))
                report = json.dumps(
                    {
                        "schema_version": "1.2",
                        "findings": [],
                        "reviewers": [
                            {
                                "name": "alpha",
                                "vendor": "anthropic",
                                "verdict": "APPROVE",
                                "scope": "Read app.py.",
                            },
                            {
                                "name": "chair",
                                "role": "chair",
                                "vendor": "openai",
                                "verdict": "APPROVE",
                            },
                        ],
                    }
                )
                return CommandResult(True, 0, report, stdout=report)

            with (
                patch.object(jury_mod, "available", return_value=True),
                patch.object(jury_mod, "run_argv", side_effect=fake_jury_run_argv),
            ):
                rc, out, err = run(["ship", config, "--root", d, "--jury", "--json"])
                # Explicit --head-sha pointing to first_head (differing from HEAD):
                # both diff_text and the isolated checkout must reflect first_head.
                rc_sha, out_sha, err_sha = run(
                    [
                        "ship",
                        config,
                        "--root",
                        d,
                        "--jury",
                        "--head-sha",
                        str(first_head),
                        "--json",
                    ]
                )

            self.assertEqual(rc, 0, out + err)
            self.assertEqual(rc_sha, 0, out_sha + err_sha)
            self.assertEqual(len(observed_jury_cwds), 2)
            checkout_path = Path(observed_jury_cwds[0]).resolve()
            self.assertNotEqual(checkout_path, root.resolve())
            self.assertEqual(checkout_path.parent, (root.resolve() / ".keel" / "worktrees"))
            self.assertTrue(checkout_path.name.startswith("review-jury-"))
            self.assertEqual(observed_checkout_files[0], (True, True))
            self.assertIn("later.py", observed_diffs[0])
            # For explicit --head-sha=first_head, later.py is absent from both checkout and diff:
            self.assertEqual(observed_checkout_files[1], (True, False))
            self.assertIn("app.py", observed_diffs[1])
            self.assertNotIn("later.py", observed_diffs[1])
            self.assertFalse(Path(observed_jury_cwds[0]).exists())
            self.assertFalse(Path(observed_jury_cwds[1]).exists())

    def test_ship_gating_jury_checkout_failure_blocks_not_skipped(self):
        from keel import jury as jury_mod
        from keel import swarm_runtime

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _run_git(root, "init", "-b", "main")
            _run_git(root, "config", "user.email", "test@example.com")
            _run_git(root, "config", "user.name", "Test User")
            (root / "README.md").write_text("base\n", encoding="utf-8")
            _run_git(root, "add", "README.md")
            _run_git(root, "commit", "-m", "base")
            _run_git(root, "checkout", "-b", "feature")
            (root / "app.py").write_text("print('hi')\n", encoding="utf-8")
            _run_git(root, "add", "app.py")
            _run_git(root, "commit", "-m", "add app")

            config = _write_raw(
                "extends: keel\ncore_version: '^0.1'\nbase_branch: main\nrepo: tmp\n"
                "gates: [build, jury]\nknobs:\n  build_gate_cmd: 'true'\n"
            )
            with (
                patch.object(jury_mod, "available", return_value=True),
                patch.object(
                    swarm_runtime,
                    "default_runner",
                    return_value=CommandResult(False, 128, "fatal: worktree add failed"),
                ),
            ):
                rc, out, err = run(["ship", config, "--root", d, "--jury", "--json"])

            self.assertEqual(rc, 1, out + err)
            payload = json.loads(out)
            self.assertEqual(payload["result"]["assessment"]["merge"]["action"], "block")
            jury_outcome = next(
                o for o in payload["result"]["gate_outcomes"] if o["gate"] == "jury"
            )
            self.assertFalse(jury_outcome["ok"])
            self.assertFalse(jury_outcome["skipped"])
            self.assertEqual(jury_outcome["findings"][0]["source"], "jury:review-checkout")

            # When rev_parse("HEAD") returns None and --head-sha is omitted, jury still
            # attempts an isolated checkout at "HEAD" rather than silently running in root.
            with (
                patch("keel.git.rev_parse", return_value=None),
                patch.object(jury_mod, "available", return_value=True),
                patch.object(
                    swarm_runtime,
                    "default_runner",
                    return_value=CommandResult(False, 128, "fatal: HEAD not resolved"),
                ),
            ):
                rc_no_head, out_no_head, _ = run(["ship", config, "--root", d, "--jury", "--json"])
            self.assertEqual(rc_no_head, 1)
            payload_no_head = json.loads(out_no_head)
            jury_outcome_no_head = next(
                o for o in payload_no_head["result"]["gate_outcomes"] if o["gate"] == "jury"
            )
            self.assertFalse(jury_outcome_no_head["ok"])
            self.assertEqual(jury_outcome_no_head["findings"][0]["source"], "jury:review-checkout")

            # Even without a jury gate, an unfetched --head-sha refuses rather than
            # silently diffing local HEAD (#1589).
            checkout_sha = git.rev_parse("HEAD", cwd=d)
            rc_unfetched, out_unfetched, _ = run(
                [
                    "ship",
                    _write_config("'true'"),
                    "--root",
                    d,
                    "--head-sha",
                    "deadbeef99999999",
                    "--json",
                ]
            )
            self.assertEqual(rc_unfetched, 1)
            self.assertEqual(
                json.loads(out_unfetched)["error"],
                f"checkout is at {checkout_sha}, PR head is deadbeef99999999; "
                "run from a worktree at deadbeef99999999",
            )

    def test_worktree_remove_resolves_relative_path_against_root_when_cwd_differs(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _run_git(root, "init", "-b", "main")
            _run_git(root, "config", "user.email", "test@example.com")
            _run_git(root, "config", "user.name", "Test User")
            (root / "README.md").write_text("base\n", encoding="utf-8")
            _run_git(root, "add", "README.md")
            _run_git(root, "commit", "-m", "base")
            wt_rel = ".keel/worktrees/review-rel-test"
            wt_abs = root / wt_rel
            wt_abs.parent.mkdir(parents=True, exist_ok=True)
            _run_git(root, "worktree", "add", "--detach", str(wt_abs), "HEAD")
            self.assertTrue(wt_abs.exists())
            other_cwd = root / "elsewhere"
            other_cwd.mkdir()

            old_cwd = os.getcwd()
            try:
                os.chdir(other_cwd)
                rc, out, err = run(["worktree-remove", wt_rel, "--root", str(root), "--json"])
            finally:
                os.chdir(old_cwd)
            self.assertEqual(rc, 0, out + err)
            self.assertTrue(json.loads(out)["removed"])
            self.assertFalse(wt_abs.exists())

    def test_docs_only_allowlist_reaches_the_ship_classification(self):
        # The knob was declared, parsed, hashed and echoed into the contract, and read
        # by nothing (#632). Pin the wire from config to the assessed tier: without the
        # allowlist the generated site file demotes a docs change to TIER-2; with it the
        # change stays TIER-1 (1 reviewer).
        import tempfile

        files = ["docs/keel/cli.md", "website/index.html"]
        base = (
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
            "repo: tmp\ngates: [build]\nknobs:\n  build_gate_cmd: 'true'\n"
            "  docs_gate_paths: ['docs/**', '*.md']\n"
        )
        without = _write_raw(base)
        with_allow = _write_raw(base + "  docs_only_allowlist: ['website/**']\n")

        def _tier(config):
            with (
                tempfile.TemporaryDirectory() as d,
                patch("keel.git.changed_files", return_value=files),
                patch("keel.git.diff", return_value=""),
            ):
                rc, out, _ = run(["ship", config, "--root", d, "--json"])
            self.assertEqual(rc, 0)
            return json.loads(out)["result"]["assessment"]["tier"]

        self.assertEqual(_tier(without), 2)
        self.assertEqual(_tier(with_allow), 1)

    def test_an_unreadable_changeset_classifies_tier_3_not_tier_2(self):
        # A non-git root makes `git diff --name-only` fail. Reading that as an empty
        # changeset lands on the *default* tier, quietly dropping a reviewer and the
        # gating jury on a change nobody could see. Fail closed instead, and say so.
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(["ship", _write_config("'true'"), "--root", d])
        self.assertEqual(rc, 0)
        self.assertIn("changed files : UNREADABLE", out)
        self.assertIn("TIER-3", out)
        self.assertIn("3 reviewer(s)", out)
        self.assertIn("jury          : gating", out)

    def test_json_dry_run_contract(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(
                [
                    "ship",
                    _write_config("'true'"),
                    "--root",
                    d,
                    "--dry-run",
                    "--json",
                    "--review-comments",
                    "summary",
                    "--no-jury",
                    "--reviewers",
                    "1",
                ]
            )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["contract"]["command"], "ship")
        self.assertTrue(data["contract"]["dry_run"])
        self.assertFalse(data["contract"]["side_effects"]["mutates_in_dry_run"])
        self.assertEqual(data["contract"]["operator_consent"]["status"], "not-required-dry-run")
        # A non-git root: the diff could not be read, which is not "0 files changed".
        self.assertIsNone(data["result"]["changed_file_count"])
        self.assertIsNone(data["result"]["changed_files"])
        self.assertTrue(data["result"]["changed_files_unreadable"])
        self.assertIsNone(data["result"]["run_ledger"]["record"]["changes"]["file_count"])
        self.assertTrue(data["result"]["run_ledger"]["record"]["changes"]["unreadable"])
        self.assertFalse(data["result"]["run_ledger"]["appended"])
        self.assertEqual(data["result"]["run_ledger"]["record"]["record_type"], "ship_run")
        self.assertEqual(data["result"]["assessment"]["merge"]["action"], "merge")
        self.assertEqual(data["result"]["issue_intake"]["status"], "needs-input")
        review = data["result"]["assessment"]["review_merge_contract"]
        self.assertEqual(review["reviewers"]["count"], 1)
        self.assertEqual(review["posting"]["mode"], "summary")
        self.assertEqual(review["jury"]["mode"], "off")

    def test_ship_json_exposes_the_resolved_team_assignment(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(
                [
                    "ship",
                    _write_team_config("'true'"),
                    "--root",
                    d,
                    "--json",
                    "--role",
                    "core",
                    "--review-delegate",
                    "agy:gemini-3.8-flash",
                ]
            )

        self.assertEqual(rc, 0)
        data = json.loads(out)
        assignment = data["result"]["assessment"]["assignment"]
        self.assertEqual(assignment["implementer"]["provider"], "codex")
        self.assertEqual(assignment["implementer"]["source"], "team.implement.by_role.core")
        # The gate is the mandatory second opinion, and it is not the implementer.
        self.assertEqual(assignment["gate"]["provider"], "claude")
        self.assertTrue(assignment["gate"]["distinct_ok"])
        # A non-git root cannot be read, so the diff classifies fail-closed at TIER-3 —
        # where this project's policy hands the review to the cross-vendor panel.
        review = data["result"]["assessment"]["review_merge_contract"]
        self.assertEqual(assignment["tier"], 3)
        self.assertEqual(assignment["review_panel"], "jury")
        self.assertEqual(assignment["reviewers"], [])
        # No host reviewer slot — and the required verdicts are the panel's ballots,
        # which `keel review --from-jury` posts one per panelist (#1015). Nothing has
        # declared the panel size yet, so the count rests on the jury's vendor floor.
        self.assertEqual(review["reviewers"]["count"], 2)
        self.assertEqual(review["reviewers"]["source"], "jury")
        self.assertEqual(review["reviewers"]["panel"], "jury")
        self.assertEqual(review["reviewers"]["slots"], [])
        self.assertEqual(review["jury"]["mode"], "gating")
        # The fixture project names no `evidence_require_distinct_vendors`, so this was
        # `assertTrue` only through the TIER-3 derivation #1065 removes. Unset is `false`
        # now, on this jury-panel tier as on every other.
        self.assertIs(review["reviewers"]["require_distinct_vendors"], False)
        # The reviewer flag is not silently dropped: there is no slot to put it in.
        self.assertIn("not dispatched", assignment["warnings"][0])

    def test_ship_live_blocks_non_ready_issue_before_gates(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(
                [
                    "ship",
                    _write_config("'false'"),
                    "--root",
                    d,
                    "--live",
                    "--json",
                    "--issue-title",
                    "Ambiguous work",
                    "--issue-body",
                    "Maybe improve this later.",
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                ]
            )
        self.assertEqual(rc, 1)
        data = json.loads(out)
        self.assertIn("contract", data)
        self.assertNotIn("result", data)
        intake = data["contract"]["issue_intake"]
        self.assertEqual(intake["status"], "needs-input")
        self.assertFalse(intake["can_mutate_code"])
        self.assertIs(intake.get("blocking"), True)
        self.assertEqual(intake.get("enforcement"), "enforced")
        self.assertTrue(intake["questions"])
        self.assertIn("issue intake: needs-input", data.get("error", ""))

    def test_ship_live_human_blocks_non_ready_issue_before_gates(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, _, err = run(
                [
                    "ship",
                    _write_config("'false'"),
                    "--root",
                    d,
                    "--live",
                    "--issue-title",
                    "Ambiguous work",
                    "--issue-body",
                    "Maybe improve this later.",
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                ]
            )
        self.assertEqual(rc, 1)
        self.assertIn("issue intake: needs-input", err)
        self.assertIn("question:", err)

    def test_ship_human_ready_issue_omits_question_count(self):
        import tempfile

        body = (
            "## Problem\nAgents need issue readiness.\n\n"
            "## Deliverable\nExpose intake status.\n\n"
            "## Acceptance criteria\n"
            "- Human output shows readiness.\n"
        )
        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(
                [
                    "ship",
                    _write_config("'true'"),
                    "--root",
                    d,
                    "--issue-title",
                    "Add intake",
                    "--issue-body",
                    body,
                ]
            )
        self.assertEqual(rc, 0)
        self.assertIn("intake        : ready", out)
        self.assertNotIn("questions", out)

    def test_ship_human_informational_needs_input_is_labelled_non_blocking(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(["ship", _write_config("'true'"), "--root", d])
        self.assertEqual(rc, 0)
        self.assertIn("intake        : needs-input (informational, non-blocking)", out)

    def test_ship_compound_json_dry_run_contract(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(
                ["ship", _write_config("'true'"), "--root", d, "--compound", "--dry-run", "--json"]
            )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["contract"]["command"], "ship")
        self.assertEqual(data["contract"]["workflow_profile"]["profile"], "compound")
        self.assertEqual(data["contract"]["workflow_profile"]["inherits"], "ship")
        self.assertEqual(
            data["contract"]["workflow_profile"]["step_overrides"]["s7"]["step"],
            "review",
        )
        self.assertIn("review_merge_contract", data["contract"])
        self.assertIn("result", data)
        # The graph marks the four overridden backbone steps as compound.
        compound_steps = {
            row["step_id"] for row in data["contract"]["graph"] if row["profile_step"] == "compound"
        }
        self.assertEqual(compound_steps, {"s4", "s7", "s9", "s11"})

    def test_ship_profile_compound_alias_matches_compound_flag(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(
                [
                    "ship",
                    _write_config("'true'"),
                    "--root",
                    d,
                    "--profile",
                    "compound",
                    "--dry-run",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["contract"]["workflow_profile"]["profile"], "compound")

    def test_ship_default_profile_is_standard(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(["ship", _write_config("'true'"), "--root", d, "--dry-run", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["contract"]["workflow_profile"]["profile"], "standard")
        self.assertTrue(all(row["profile_step"] == "standard" for row in data["contract"]["graph"]))

    def test_ship_compound_composes_with_jury(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(
                [
                    "ship",
                    _write_config("'true'"),
                    "--root",
                    d,
                    "--compound",
                    "--jury",
                    "--dry-run",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["contract"]["workflow_profile"]["profile"], "compound")
        self.assertTrue(data["contract"]["review_merge_contract"]["jury"]["enabled"])

    def test_ship_v2_is_not_a_subcommand(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
            cli.main(["ship-v2", "x.yaml", "--dry-run", "--json"])
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("invalid choice: 'ship-v2'", err.getvalue())

    def test_plan_compound_profile_contract(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(
                [
                    "plan",
                    _write_config("'true'"),
                    "--root",
                    d,
                    "--command",
                    "ship",
                    "--profile",
                    "compound",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["contract"]["workflow_profile"]["profile"], "compound")

    def test_json_contract_matches_assessment_for_tier3_auto_jury(self):
        # The only test here with a non-empty diff *and* jury in ``gates:``, so the
        # only one that would reach a real ``jury`` install — see ``setUpModule``.
        # What is under test is the contract tier-3 resolves to, not the review.
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _run_git(root, "init", "-b", "main")
            _run_git(root, "config", "user.email", "test@example.com")
            _run_git(root, "config", "user.name", "Test User")
            (root / "README.md").write_text("base\n", encoding="utf-8")
            _run_git(root, "add", "README.md")
            _run_git(root, "commit", "-m", "base")
            _run_git(root, "checkout", "-b", "feature")
            workflow = root / ".github" / "workflows" / "ci.yml"
            workflow.parent.mkdir(parents=True)
            # Privileged on purpose. Since #845 the tier is read from the diff, so a
            # workflow whose change touches nothing privileged downgrades to TIER-2 —
            # which would leave this test asserting tier-3 against a tier-2 change and
            # quietly stop exercising the gating-jury path it exists for.
            workflow.write_text("name: ci\npermissions:\n  contents: write\n", encoding="utf-8")
            _run_git(root, "add", ".github/workflows/ci.yml")
            _run_git(root, "commit", "-m", "change workflow")

            config = _write_raw(
                "extends: keel\ncore_version: '^0.1'\nbase_branch: main\nrepo: tmp\n"
                "gates: [build, jury]\nknobs:\n  build_gate_cmd: 'true'\n"
                "  tier3_globs: ['.github/workflows/**']\n"
            )
            rc, out, _ = run(["ship", config, "--root", d, "--dry-run", "--json"])

        self.assertEqual(rc, 0)
        data = json.loads(out)
        contract_review = data["contract"]["review_merge_contract"]
        assessment_review = data["result"]["assessment"]["review_merge_contract"]
        self.assertEqual(contract_review["reviewers"]["tier"], 3)
        self.assertEqual(contract_review["reviewers"]["count"], 3)
        self.assertEqual(contract_review["reviewers"]["source"], "risk-tier")
        self.assertEqual(contract_review["jury"]["mode"], "gating")
        self.assertEqual(contract_review, assessment_review)

    def test_ship_rejects_conflicting_live_and_dry_run_flags(self):
        rc, _, err = run(["ship", _write_config("'true'"), "--dry-run", "--live"])
        self.assertEqual(rc, 1)
        self.assertIn("cannot be used together", err)

    def test_ship_live_json_blocks_before_running_gates_without_consent(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(
                [
                    "ship",
                    _write_config("'false'"),
                    "--root",
                    d,
                    "--live",
                    "--json",
                    "--target",
                    "issue #82",
                ]
            )
        self.assertEqual(rc, 1)
        data = json.loads(out)
        self.assertIn("contract", data)
        self.assertNotIn("result", data)
        self.assertEqual(data["contract"]["operator_consent"]["status"], "missing")
        self.assertIn("github", data["contract"]["operator_consent"]["missing_scope"])
        self.assertIn("filesystem", data.get("error", ""))
        self.assertIn("git", data.get("error", ""))
        self.assertIn("github", data.get("error", ""))
        self.assertIn("--approve-scope", data.get("error", ""))

    def test_ship_live_json_runs_after_consent(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(
                [
                    "ship",
                    _write_config("'true'"),
                    "--root",
                    d,
                    "--live",
                    "--json",
                    "--target",
                    "issue #82",
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                ]
            )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["contract"]["mode"], "live")
        self.assertEqual(data["contract"]["operator_consent"]["status"], "approved")
        self.assertIn("result", data)

    def test_ship_live_can_append_structured_ledger_record(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            rc, out, _ = run(
                [
                    "ship",
                    config,
                    "--root",
                    d,
                    "--live",
                    "--json",
                    "--append-ledger",
                    "--run-id",
                    "RUN-140",
                    "--issue",
                    "140",
                    "--pull-request",
                    "160",
                    "--capture-status",
                    "skipped",
                    "--capture-reason",
                    "no capture hook configured",
                    "--implementer",
                    "codex:gpt-5",
                    "--reviewer-agent",
                    "reviewer-a:gpt-5",
                    "--reviewer-agent",
                    "reviewer-b:claude",
                    "--tester",
                    "tester:gpt-5-mini",
                    "--host-agent",
                    "claude",
                    "--transport",
                    "mcp",
                    "--profile",
                    "compound",
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                ]
            )
            ledger_path = Path(d) / "state" / "runs.jsonl"
            rc_read, out_read, _ = run(["ledger", config, "--root", d, "--json"])

        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertTrue(data["result"]["run_ledger"]["appended"])
        self.assertEqual(data["result"]["run_ledger"]["path"], str(ledger_path.resolve()))
        self.assertEqual(data["result"]["run_ledger"]["record"]["issue"]["number"], 140)
        self.assertEqual(rc_read, 0)
        read = json.loads(out_read)
        self.assertEqual(read["record_count"], 1)
        self.assertEqual(read["records"][0]["run_id"], "RUN-140")
        self.assertEqual(read["records"][0]["capture"]["status"], "skipped")
        self.assertEqual(read["records"][0]["capture"]["marker_reason"], "no-policy")
        self.assertEqual(
            read["records"][0]["capture"]["marker"],
            "compound-learning: pr=160 status=skipped:no-policy",
        )
        self.assertEqual(read["records"][0]["actors"]["implementer"], "codex:gpt-5")
        self.assertEqual(
            read["records"][0]["actors"]["reviewers"], ["reviewer-a:gpt-5", "reviewer-b:claude"]
        )
        run_context = read["records"][0]["run_context"]
        self.assertEqual(run_context["host_agent"], "claude")
        self.assertEqual(run_context["transport"], "mcp")
        self.assertEqual(run_context["profile"], "compound")
        # jury_mode is derived from the resolved review contract.
        self.assertIn(run_context["jury_mode"], ("off", "advisory", "gating"))
        # consent is derived from the resolved operator-consent contract.
        self.assertEqual(run_context["consent"]["status"], "approved")
        self.assertEqual(read["records"][0]["redaction"]["status"], "applied")

    def test_ship_ledger_transport_defaults_to_resolved_transport(self):
        # With no --transport flag, the record carries the resolved transport.
        # Patch capability detection so `gh` resolves deterministically offline.
        import tempfile

        fake_report = runtime.CapabilityReport(
            (
                runtime.Capability("shell", True, "ok", "test"),
                runtime.Capability("git", True, "ok", "test"),
                runtime.Capability("worktree", True, "ok", "test"),
                runtime.Capability("gh", True, "ok", "test"),
                runtime.Capability("gh-auth", True, "ok", "test"),
                runtime.Capability("github-mcp", False, "missing", "test"),
            )
        )
        with (
            tempfile.TemporaryDirectory() as d,
            patch("keel.cli.runtime.detect", return_value=fake_report),
        ):
            config = _write_config_with_ledger("'true'")
            rc, out, _ = run(
                [
                    "ship",
                    config,
                    "--root",
                    d,
                    "--live",
                    "--json",
                    "--append-ledger",
                    "--run-id",
                    "RUN-141",
                    "--issue",
                    "141",
                    "--pull-request",
                    "161",
                    "--capture-status",
                    "skipped",
                    "--capture-reason",
                    "no capture hook configured",
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                ]
            )
            rc_read, out_read, _ = run(["ledger", config, "--root", d, "--json"])

        data = json.loads(out)
        self.assertTrue(data["result"]["run_ledger"]["appended"])
        self.assertEqual(rc_read, 0)
        run_context = json.loads(out_read)["records"][0]["run_context"]
        self.assertEqual(run_context["transport"], "gh")
        self.assertIsNone(run_context["host_agent"])
        self.assertEqual(run_context["profile"], "standard")
        self.assertEqual(
            data["result"]["run_ledger"]["warnings"],
            ["missing host_agent in live run context"],
        )

    def test_ship_live_append_strict_run_context_blocks_missing_host_agent(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            rc, out, _ = run(
                [
                    "ship",
                    config,
                    "--root",
                    d,
                    "--live",
                    "--json",
                    "--append-ledger",
                    "--run-id",
                    "RUN-264",
                    "--issue",
                    "264",
                    "--pull-request",
                    "275",
                    "--capture-status",
                    "skipped",
                    "--capture-reason",
                    "no capture hook configured",
                    "--strict-run-context",
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                ]
            )
            ledger_path = Path(d) / "state" / "runs.jsonl"

        self.assertEqual(rc, 1)
        data = json.loads(out)
        self.assertIn("missing host_agent", data["error"])
        self.assertFalse(ledger_path.exists())

    def test_ship_live_append_strict_run_context_human_output(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, _, err = run(
                [
                    "ship",
                    _write_config_with_ledger("'true'"),
                    "--root",
                    d,
                    "--live",
                    "--append-ledger",
                    "--run-id",
                    "RUN-264-H",
                    "--issue",
                    "264",
                    "--pull-request",
                    "275",
                    "--capture-status",
                    "skipped",
                    "--capture-reason",
                    "no capture hook configured",
                    "--strict-run-context",
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                ]
            )

        self.assertEqual(rc, 1)
        self.assertIn("missing host_agent", err)

    def test_ship_human_append_warns_on_missing_host_agent(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(
                [
                    "ship",
                    _write_config_with_ledger("'true'"),
                    "--root",
                    d,
                    "--live",
                    "--append-ledger",
                    "--run-id",
                    "RUN-265",
                    "--issue",
                    "265",
                    "--pull-request",
                    "276",
                    "--capture-status",
                    "skipped",
                    "--capture-reason",
                    "no capture hook configured",
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                ]
            )

        self.assertEqual(rc, 0)
        self.assertIn("run context   : warning: missing host_agent", out)

    def _append_ledger_run(self, root, *, implementer, run_id):
        return run(
            [
                "ship",
                _write_config_with_ledger("'true'"),
                "--root",
                root,
                "--live",
                "--json",
                "--append-ledger",
                "--run-id",
                run_id,
                "--issue",
                "1013",
                "--pull-request",
                "2652",
                "--capture-status",
                "skipped",
                "--capture-reason",
                "no capture hook configured",
                "--implementer",
                implementer,
                "--host-agent",
                "claude",
                "--approve-scope",
                "filesystem,git,github",
                "--operator",
                "tester",
            ]
        )

    def test_append_ledger_warns_on_a_vendor_keel_never_produces(self):
        # The live run recorded `gemini:` where keel's vocabulary says `agy` (#1013).
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = self._append_ledger_run(
                d, implementer="gemini:gemini-3.8-flash-high", run_id="RUN-1013-BAD"
            )

        self.assertEqual(rc, 0)
        warnings = json.loads(out)["result"]["run_ledger"]["warnings"]
        self.assertTrue(any("implementer vendor 'gemini'" in w for w in warnings), warnings)

    def test_the_unknown_vendor_warning_does_not_block_the_append(self):
        # A warning, not a refusal: the live ledger already carries such records, and
        # a missing record is worse evidence than a flagged one.
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            _, out, _ = self._append_ledger_run(
                d, implementer="gemini:gemini-3.8-flash-high", run_id="RUN-1013-BAD2"
            )

        self.assertTrue(json.loads(out)["result"]["run_ledger"]["appended"])

    def test_a_known_vendor_produces_no_warning(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            _, out, _ = self._append_ledger_run(
                d, implementer="agy:gemini-3.8-flash-high", run_id="RUN-1013-OK"
            )

        self.assertEqual(json.loads(out)["result"]["run_ledger"]["warnings"], [])

    def test_the_unknown_vendor_warning_reaches_human_output(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(
                [
                    "ship",
                    _write_config_with_ledger("'true'"),
                    "--root",
                    d,
                    "--live",
                    "--append-ledger",
                    "--run-id",
                    "RUN-1013-HUMAN",
                    "--issue",
                    "1013",
                    "--pull-request",
                    "2653",
                    "--capture-status",
                    "skipped",
                    "--capture-reason",
                    "no capture hook configured",
                    "--implementer",
                    "gemini:gemini-3.8-flash-high",
                    "--host-agent",
                    "claude",
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                ]
            )

        self.assertEqual(rc, 0)
        self.assertIn("warning: implementer vendor 'gemini'", out)

    def test_no_implementer_recorded_produces_no_vocabulary_warning(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            _, out, _ = self._append_ledger_run(d, implementer="  ", run_id="RUN-1013-BLANK")

        self.assertEqual(json.loads(out)["result"]["run_ledger"]["warnings"], [])

    def test_dry_run_skips_the_vocabulary_warning(self):
        # Nothing is written, so there is nothing to flag.
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            _, out, _ = run(
                [
                    "ship",
                    _write_config_with_ledger("'true'"),
                    "--root",
                    d,
                    "--json",
                    "--implementer",
                    "gemini:gemini-3.8-flash-high",
                ]
            )

        self.assertEqual(json.loads(out)["result"]["run_ledger"]["warnings"], [])

    def test_ship_json_exposes_the_ship_provenance_artifact_body(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            _, out, _ = self._append_ledger_run(
                d, implementer="agy:gemini-3.8-flash-high", run_id="RUN-1013-PROV"
            )

        body = json.loads(out)["result"]["artifact_bodies"]["ship_provenance"]
        self.assertIn("keel.ship-provenance.v1", body)
        self.assertIn("run-id: RUN-1013-PROV", body)
        self.assertIn("issue: #1013", body)
        # Derived from the ledger record's actors.implementer, through agents — the
        # whole point is that this body cannot disagree with `keel attribution`.
        self.assertIn("agent-label: agent:agy", body)
        self.assertIn("model-label: model:gemini-3", body)

    def test_ship_json_provenance_degrades_without_an_implementer(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            _, out, _ = run(["ship", _write_config_with_ledger("'true'"), "--root", d, "--json"])

        body = json.loads(out)["result"]["artifact_bodies"]["ship_provenance"]
        self.assertIn("keel.ship-provenance.v1", body)
        self.assertIn("agent-label: not recorded", body)

    def test_ship_json_uses_learning_policy_in_ledger_record(self):
        import tempfile

        body = (
            "## Problem\nLearning policy must affect ship records.\n\n"
            "## Deliverable\nEmit the configured learning decision.\n\n"
            "## Acceptance criteria\n"
            "- JSON contains create-learning.\n"
        )
        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger(
                "'true'",
                extra_policy_pack_lines=[
                    "  capture:",
                    "    enabled: true",
                    "    mode: extension",
                    "    learning:",
                    "      enabled: true",
                    "      mode: create-learning",
                    "      reason: new invariant",
                ],
            )
            rc, out, _ = run(
                [
                    "ship",
                    config,
                    "--root",
                    d,
                    "--dry-run",
                    "--json",
                    "--issue-title",
                    "Release invariant",
                    "--issue-body",
                    body,
                    "--issue-label",
                    "enhancement,release",
                    "--pull-request",
                    "181",
                    "--capture-status",
                    "applied",
                ]
            )

        self.assertEqual(rc, 0)
        learning = json.loads(out)["result"]["run_ledger"]["record"]["capture"]["learning"]
        self.assertEqual(learning["decision"], "create-learning")
        self.assertEqual(learning["reason"], "new invariant")
        self.assertTrue(learning["durable_artifact"])

    def test_ship_json_uses_existing_ledger_and_issue_context_for_learning_dedupe(self):
        import tempfile

        body = (
            "## Problem\nLearning dedupe needs issue context.\n\n"
            "## Deliverable\nUse title and labels in the fingerprint.\n\n"
            "## Acceptance criteria\n"
            "- Same title and labels duplicate.\n"
            "- Different title does not duplicate.\n"
        )
        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger(
                "'true'",
                extra_policy_pack_lines=[
                    "  capture:",
                    "    enabled: true",
                    "    mode: extension",
                    "    learning:",
                    "      enabled: true",
                    "      mode: create-learning",
                ],
            )
            first = [
                "ship",
                config,
                "--root",
                d,
                "--live",
                "--append-ledger",
                "--json",
                "--run-id",
                "RUN-FIRST",
                "--issue-title",
                "Release invariant",
                "--issue-body",
                body,
                "--issue-label",
                "enhancement,release",
                "--pull-request",
                "181",
                "--capture-status",
                "applied",
                "--approve-scope",
                "filesystem,git,github",
                "--operator",
                "tester",
            ]
            rc_first, _, _ = run(first)
            second = [
                "ship",
                config,
                "--root",
                d,
                "--dry-run",
                "--json",
                "--issue-title",
                "Release invariant",
                "--issue-body",
                body,
                "--issue-label",
                "enhancement,release",
                "--pull-request",
                "182",
                "--capture-status",
                "applied",
            ]
            rc_second, out_second, _ = run(second)
            different_title = [
                "ship",
                config,
                "--root",
                d,
                "--dry-run",
                "--json",
                "--issue-title",
                "Different release invariant",
                "--issue-body",
                body,
                "--issue-label",
                "enhancement,release",
                "--pull-request",
                "183",
                "--capture-status",
                "applied",
            ]
            rc_third, out_third, _ = run(different_title)

        self.assertEqual(rc_first, 0)
        self.assertEqual(rc_second, 0)
        duplicate = json.loads(out_second)["result"]["run_ledger"]["record"]["capture"]["learning"]
        self.assertEqual(duplicate["decision"], "duplicate")
        self.assertEqual(duplicate["duplicate_of"], "RUN-FIRST")
        self.assertEqual(rc_third, 0)
        not_duplicate = json.loads(out_third)["result"]["run_ledger"]["record"]["capture"][
            "learning"
        ]
        self.assertEqual(not_duplicate["decision"], "create-learning")
        self.assertNotIn("duplicate_of", not_duplicate)

    def test_ship_json_blocks_on_malformed_existing_ledger_before_record_build(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            ledger_path = Path(d) / "state" / "runs.jsonl"
            ledger_path.parent.mkdir(parents=True)
            ledger_path.write_text("{", encoding="utf-8")
            rc, _, err = run(
                [
                    "ship",
                    config,
                    "--root",
                    d,
                    "--dry-run",
                    "--json",
                    "--capture-status",
                    "applied",
                ]
            )

        self.assertEqual(rc, 1)
        self.assertIn("invalid ledger", err)

    def test_ship_live_append_redacts_capture_record_before_write(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger(
                "'true'",
                extra_policy_pack_lines=[
                    "  capture_redaction:",
                    "    deny_patterns:",
                    "      - id: private-host",
                    "        pattern: 'internal\\.example\\.test'",
                ],
            )
            rc, out, _ = run(
                [
                    "ship",
                    config,
                    "--root",
                    d,
                    "--live",
                    "--json",
                    "--append-ledger",
                    "--capture-status",
                    "skipped",
                    "--capture-reason",
                    "Bearer abcdefghijklmnopqrstuvwxyz at internal.example.test",
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                ]
            )
            rc_read, out_read, _ = run(["ledger", config, "--root", d, "--json"])

        self.assertEqual(rc, 0)
        self.assertEqual(rc_read, 0)
        written = json.loads(out_read)["records"][0]
        serialized = json.dumps(written, sort_keys=True)
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz", serialized)
        self.assertNotIn("internal.example.test", serialized)
        self.assertEqual(written["redaction"]["redaction_count"], 2)
        self.assertEqual(json.loads(out)["result"]["run_ledger"]["record"], written)

    def test_ship_live_append_skips_write_when_redaction_policy_invalid(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger(
                "'true'",
                extra_policy_pack_lines=[
                    "  capture_redaction:",
                    "    deny_patterns:",
                    "      - id: bad-regex",
                    "        pattern: '['",
                ],
            )
            rc, out, _ = run(
                [
                    "ship",
                    config,
                    "--root",
                    d,
                    "--live",
                    "--json",
                    "--append-ledger",
                    "--capture-status",
                    "skipped",
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                ]
            )
            ledger_path = Path(d) / "state" / "runs.jsonl"

        self.assertEqual(rc, 1)
        self.assertIn("capture redaction policy invalid", json.loads(out)["error"])
        self.assertFalse(ledger_path.exists())

    def test_ship_live_append_reports_invalid_redaction_policy_in_human_output(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger(
                "'true'",
                extra_policy_pack_lines=[
                    "  capture_redaction:",
                    "    deny_patterns:",
                    "      - id: bad-regex",
                    "        pattern: '['",
                ],
            )
            rc, _, err = run(
                [
                    "ship",
                    config,
                    "--root",
                    d,
                    "--live",
                    "--append-ledger",
                    "--capture-status",
                    "skipped",
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                ]
            )

        self.assertEqual(rc, 1)
        self.assertIn("capture redaction policy invalid", err)

    def test_ship_json_invalid_redaction_policy_uses_default_redaction_for_output(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger(
                "'true'",
                extra_policy_pack_lines=[
                    "  capture_redaction:",
                    "    deny_patterns:",
                    "      - id: bad-regex",
                    "        pattern: '['",
                ],
            )
            rc, out, _ = run(
                [
                    "ship",
                    config,
                    "--root",
                    d,
                    "--dry-run",
                    "--json",
                    "--capture-status",
                    "skipped",
                    "--capture-reason",
                    "Bearer abcdefghijklmnopqrstuvwxyz should not leak",
                ]
            )

        self.assertEqual(rc, 0)
        data = json.loads(out)
        record = data["result"]["run_ledger"]["record"]
        serialized = json.dumps(record, sort_keys=True)
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz", serialized)
        self.assertEqual(record["redaction"]["status"], "partial")
        self.assertEqual(record["redaction"]["reason"], "invalid-policy")
        self.assertEqual(record["redaction"]["redaction_count"], 1)

    def test_ship_json_invalid_redaction_policy_keeps_valid_project_redactions(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger(
                "'true'",
                extra_policy_pack_lines=[
                    "  capture_redaction:",
                    "    deny_patterns:",
                    "      - id: private-host",
                    "        pattern: 'internal\\.example\\.test'",
                    "      - id: bad-regex",
                    "        pattern: '['",
                ],
            )
            rc, out, _ = run(
                [
                    "ship",
                    config,
                    "--root",
                    d,
                    "--dry-run",
                    "--json",
                    "--capture-status",
                    "skipped",
                    "--capture-reason",
                    "Bearer abcdefghijklmnopqrstuvwxyz at internal.example.test",
                ]
            )

        self.assertEqual(rc, 0)
        record = json.loads(out)["result"]["run_ledger"]["record"]
        serialized = json.dumps(record, sort_keys=True)
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz", serialized)
        self.assertNotIn("internal.example.test", serialized)
        self.assertEqual(record["redaction"]["status"], "partial")
        self.assertEqual(record["redaction"]["redaction_count"], 2)

    def test_ship_live_append_requires_capture_status(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            rc, out, _ = run(
                [
                    "ship",
                    config,
                    "--root",
                    d,
                    "--live",
                    "--json",
                    "--append-ledger",
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                ]
            )
            self.assertEqual(rc, 1)
            data = json.loads(out)
            self.assertTrue(
                data["error"].startswith(
                    "--capture-status is required when --live --append-ledger is used;"
                )
            )
            cmd = data["error"].split(": `", 1)[1].rstrip("`")
            rc2, out2, _ = run(shlex.split(cmd)[1:] + ["--json"])
            self.assertEqual(rc2, 0)
            self.assertTrue(json.loads(out2)["result"]["run_ledger"]["appended"])

    def test_ship_live_append_requires_capture_status_human_output(self):
        rc, _, err = run(
            [
                "ship",
                _write_config_with_ledger("'true'"),
                "--live",
                "--append-ledger",
                "--approve-scope",
                "filesystem,git,github",
                "--operator",
                "tester",
            ]
        )
        self.assertEqual(rc, 1)
        self.assertIn("--capture-status is required", err)
        self.assertIn("--capture-status not-run", err)

    def test_ship_rejects_invalid_capture_status_before_command_runs(self):
        parser = cli.build_parser()

        with self.assertRaises(SystemExit):
            parser.parse_args(
                [
                    "ship",
                    _write_config_with_ledger("'true'"),
                    "--capture-status",
                    "skipped:not-allowed",
                ]
            )

    def test_rebased_pr_can_record_gates_for_its_new_head(self):
        # The #945 regression. Gates are keyed on (pr, head_sha) so a rebase needs a
        # second record, but the capture-marker guard is keyed on the PR alone and
        # refused every one — leaving a rebased PR permanently unmergeable. Ship the
        # same PR twice at two heads and assert the second head is authorized.
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            first, second = "a" * 40, "b" * 40
            rc_first, _, _ = run(
                [
                    "ship",
                    config,
                    "--root",
                    d,
                    "--live",
                    "--append-ledger",
                    "--run-id",
                    "RUN-945-A",
                    "--pull-request",
                    "940",
                    "--head-sha",
                    first,
                    "--capture-status",
                    "deferred",
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                ]
            )
            rc_second, out_second, _ = run(
                [
                    "ship",
                    config,
                    "--root",
                    d,
                    "--live",
                    "--append-ledger",
                    "--json",
                    "--run-id",
                    "RUN-945-B",
                    "--pull-request",
                    "940",
                    "--head-sha",
                    second,
                    "--capture-status",
                    cli.CAPTURE_STATUS_NOT_RUN,
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                ]
            )
            appended = json.loads(out_second)["result"]["run_ledger"]
            records = ledger.read_records(appended["path"])

        self.assertEqual(rc_first, 0)
        self.assertEqual(rc_second, 0)
        self.assertTrue(appended["appended"])
        self.assertNotIn("skipped", appended)
        # The point of the append: keel merge can now authorize the rebased head.
        self.assertTrue(ledger.gates_pass_for_head(records, 940, second)[0])

    def test_capture_status_not_run_records_no_capture_claim(self):
        # The record must assert nothing about capture: no marker to clash with the
        # PR's real one, and no status for a capture reader to mistake for an outcome.
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            rc, out, _ = run(
                [
                    "ship",
                    config,
                    "--root",
                    d,
                    "--live",
                    "--append-ledger",
                    "--json",
                    "--pull-request",
                    "940",
                    "--head-sha",
                    "c" * 40,
                    "--capture-status",
                    cli.CAPTURE_STATUS_NOT_RUN,
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                ]
            )
            records = ledger.read_records(json.loads(out)["result"]["run_ledger"]["path"])

        self.assertEqual(rc, 0)
        self.assertEqual(len(records), 1)
        self.assertIsNone(records[0]["capture"]["marker"])
        self.assertIsNone(records[0]["capture"]["status"])
        self.assertIs(records[0]["capture"]["not_run"], True)
        self.assertFalse(ledger._is_merged_ship_run(records[0]))

    def test_a_missing_marker_is_still_reported_without_the_declaration(self):
        # The counterweight to the test above. `not_run` must earn its exemption by
        # being declared: inferring "never attempted" from a null marker would
        # reclassify every genuinely lost marker as fine, which is the fail-open the
        # flag exists to avoid. Same record, declaration removed, still merged.
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            _, out, _ = run(
                [
                    "ship",
                    config,
                    "--root",
                    d,
                    "--live",
                    "--append-ledger",
                    "--json",
                    "--pull-request",
                    "940",
                    "--head-sha",
                    "d" * 40,
                    "--capture-status",
                    cli.CAPTURE_STATUS_NOT_RUN,
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                ]
            )
            record = ledger.read_records(json.loads(out)["result"]["run_ledger"]["path"])[0]

        undeclared = {**record, "capture": {**record["capture"], "not_run": False}}
        self.assertTrue(ledger._is_merged_ship_run(undeclared))
        health = ledger.capture_health_summary([undeclared])
        self.assertEqual(1, health["counts"]["missing_marker"])

    def test_not_run_refuses_a_capture_artifact(self):
        # The pair states both "no capture happened" and "here is what it produced".
        # The ledger is evidence; a self-contradicting record is worse than a quieter
        # one, and capture-reconcile would have to guess which half to believe.
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(
                [
                    "ship",
                    _write_config_with_ledger("'true'"),
                    "--root",
                    d,
                    "--live",
                    "--append-ledger",
                    "--json",
                    "--pull-request",
                    "940",
                    "--capture-status",
                    cli.CAPTURE_STATUS_NOT_RUN,
                    "--capture-artifact",
                    "artifacts/940.md",
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                ]
            )

        self.assertEqual(rc, 1)
        self.assertIn("contradicts", json.loads(out)["error"])

    def test_not_run_refuses_a_capture_artifact_human_output(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, _, err = run(
                [
                    "ship",
                    _write_config_with_ledger("'true'"),
                    "--root",
                    d,
                    "--live",
                    "--append-ledger",
                    "--pull-request",
                    "940",
                    "--capture-status",
                    cli.CAPTURE_STATUS_NOT_RUN,
                    "--capture-artifact",
                    "artifacts/940.md",
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                ]
            )

        self.assertEqual(rc, 1)
        self.assertIn("contradicts", err)

    def test_a_rebase_re_record_reports_no_capture_gap(self):
        # The defect this flag was added for: the re-record read as a merged PR whose
        # marker had gone missing, so `keel ledger` reported a capture gap for a PR
        # that had not merged and whose real marker was sitting in the first record.
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            for run_id, sha, status in (
                ("RUN-A", "a" * 40, "deferred"),
                ("RUN-B", "b" * 40, cli.CAPTURE_STATUS_NOT_RUN),
            ):
                _, out, _ = run(
                    [
                        "ship",
                        config,
                        "--root",
                        d,
                        "--live",
                        "--append-ledger",
                        "--json",
                        "--run-id",
                        run_id,
                        "--pull-request",
                        "940",
                        "--head-sha",
                        sha,
                        "--capture-status",
                        status,
                        "--approve-scope",
                        "filesystem,git,github",
                        "--operator",
                        "tester",
                    ]
                )
            records = ledger.read_records(json.loads(out)["result"]["run_ledger"]["path"])

        counts = ledger.capture_health_summary(records)["counts"]
        self.assertEqual(0, counts["missing_marker"])
        # The PR's one real marker is still seen; the exemption is not a blindfold.
        self.assertEqual(1, counts["deferred"])

    def test_capture_status_not_run_is_not_a_capture_outcome(self):
        # It means "no capture happened", so it must never round-trip as a marker
        # asserting one. Keeping it out of capture.STATUSES is what guarantees that.
        self.assertNotIn(cli.CAPTURE_STATUS_NOT_RUN, capture.STATUSES)
        with self.assertRaises(capture.CaptureError):
            capture.normalize_status(cli.CAPTURE_STATUS_NOT_RUN)
        with self.assertRaises(capture.CaptureError):
            capture.parse_marker(f"compound-learning: pr=940 status={cli.CAPTURE_STATUS_NOT_RUN}")

    def test_ledger_reads_missing_file_as_empty(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(["ledger", _write_config_with_ledger("'true'"), "--root", d, "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["status"], "missing")
        self.assertEqual(data["records"], [])
        self.assertEqual(data["capture_health"]["status"], "clean")

    def test_ledger_human_output_and_limit(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            # Distinct PRs: two capture markers on one PR is the invalid state
            # capture-verify refuses, and the append now declines to create it.
            for run_id, pr in (("RUN-1", "160"), ("RUN-2", "161")):
                rc, _, _ = run(
                    [
                        "ship",
                        config,
                        "--root",
                        d,
                        "--live",
                        "--append-ledger",
                        "--run-id",
                        run_id,
                        "--pull-request",
                        pr,
                        "--capture-status",
                        "skipped",
                        "--approve-scope",
                        "filesystem,git,github",
                        "--operator",
                        "tester",
                    ]
                )
                self.assertEqual(rc, 0)
            rc, out, _ = run(["ledger", config, "--root", d, "--limit", "1"])
            rc_json, out_json, _ = run(["ledger", config, "--root", d, "--limit", "1", "--json"])

        self.assertEqual(rc, 0)
        self.assertIn("keel ledger", out)
        self.assertIn("records       : 1", out)
        self.assertIn("capture       : clean", out)
        self.assertIn("capture gaps  : 0", out)
        self.assertEqual(rc_json, 0)
        read = json.loads(out_json)
        self.assertEqual(read["records"][0]["run_id"], "RUN-2")
        self.assertEqual(read["capture_health"]["counts"]["skipped"], 1)

    def test_repeating_the_ledger_append_does_not_duplicate_a_capture_marker(self):
        # Re-running the append is the natural retry after a crash mid-s11. A second
        # marker for the same PR makes capture-verify refuse the whole session
        # ("multiple capture markers found for merged PR") and capture-reconcile return
        # `blocked` with no actions — recoverable only by editing the ledger by hand.
        # So the retry must be a no-op, not the thing that bricks the run.
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            argv = [
                "ship",
                config,
                "--root",
                d,
                "--live",
                "--append-ledger",
                "--run-id",
                "ship-42",
                "--pull-request",
                "7",
                "--capture-status",
                "skipped",
                "--approve-scope",
                "filesystem,git,github",
                "--operator",
                "tester",
            ]
            first_rc, first_out, _ = run(argv)
            second_rc, second_out, _ = run(argv)
            verify_rc, verify_out, _ = run(
                ["capture-verify", config, "--root", d, "--merged-pr", "7"]
            )
            read_rc, read_json, _ = run(["ledger", config, "--root", d, "--json"])

        self.assertEqual((first_rc, second_rc, read_rc), (0, 0, 0))
        self.assertIn("ledger append : yes", first_out)
        self.assertIn("ledger append : skipped", second_out)
        self.assertIn("this head already has a capture marker (run ship-42)", second_out)
        self.assertIn(
            "to re-record gates on this head without a capture marker: `keel ship ", second_out
        )
        self.assertEqual(len(json.loads(read_json)["records"]), 1)
        # …and the session stays verifiable, which is the whole point.
        self.assertEqual(verify_rc, 0)
        self.assertNotIn("multiple capture markers", verify_out)

    def test_duplicate_capture_marker_suggested_command_resolves_refusal(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            argv = [
                "ship",
                config,
                "--root",
                d,
                "--live",
                "--append-ledger",
                "--run-id",
                "ship-42",
                "--issue",
                "1507",
                "--pull-request",
                "7",
                "--head-sha",
                "a" * 40,
                "--capture-status",
                "skipped",
                "--approve-scope",
                "filesystem,git,github",
                "--operator",
                "tester",
            ]
            run(argv)
            _, second_out, _ = run(argv)
            self.assertIn("capture marker: `keel ship ", second_out)
            cmd = second_out.split("capture marker: `", 1)[1].split("`", 1)[0]
            retry_argv = shlex.split(cmd.replace("<new-run-id>", "ship-43"))[1:] + ["--json"]
            rc, retry_out, _ = run(retry_argv)
            retry_ledger = json.loads(retry_out)["result"]["run_ledger"]
            records = ledger.read_records(retry_ledger["path"])
        self.assertEqual(rc, 0)
        self.assertTrue(retry_ledger["appended"])
        self.assertNotIn("skipped", retry_ledger)
        self.assertEqual(len(records), 2)
        self.assertEqual(records[-1]["run_id"], "ship-43")
        self.assertTrue(ledger.gates_pass_for_head(records, 7, "a" * 40)[0])

    def test_capture_verify_reports_complete_from_ledger_marker(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            rc_ship, _, _ = run(
                [
                    "ship",
                    config,
                    "--root",
                    d,
                    "--live",
                    "--append-ledger",
                    "--pull-request",
                    "160",
                    "--capture-status",
                    "skipped",
                    "--capture-reason",
                    "no capture hook configured",
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                ]
            )
            rc, out, _ = run(
                ["capture-verify", config, "--root", d, "--merged-pr", "160", "--json"]
            )

        self.assertEqual(rc_ship, 0)
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["verification"]["status"], "complete")
        self.assertEqual(
            data["verification"]["results"][0]["marker"],
            "compound-learning: pr=160 status=skipped:no-policy",
        )

    def test_capture_verify_reports_missing_marker(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            rc, out, _ = run(
                ["capture-verify", config, "--root", d, "--merged-pr", "160", "--json"]
            )

        self.assertEqual(rc, 1)
        data = json.loads(out)
        self.assertEqual(data["verification"]["status"], "incomplete")
        self.assertEqual(data["verification"]["results"][0]["status"], "missing")

    def test_capture_verify_human_output(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            rc_ship, _, _ = run(
                [
                    "ship",
                    config,
                    "--root",
                    d,
                    "--live",
                    "--append-ledger",
                    "--pull-request",
                    "160",
                    "--capture-status",
                    "applied",
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                ]
            )
            rc, out, _ = run(["capture-verify", config, "--root", d, "--merged-pr", "160"])

        self.assertEqual(rc_ship, 0)
        self.assertEqual(rc, 0)
        self.assertIn("keel capture-verify", out)
        self.assertIn("ok  PR #160", out)

    def test_capture_verify_reports_config_and_ledger_errors(self):
        import tempfile

        rc_missing, _, err_missing = run(["capture-verify", "/no/such.yaml", "--merged-pr", "160"])
        self.assertEqual(rc_missing, 1)
        self.assertIn("no such config", err_missing)

        rc_invalid, _, err_invalid = run(
            ["capture-verify", _write_raw("extends: keel\n"), "--merged-pr", "160"]
        )
        self.assertEqual(rc_invalid, 1)
        self.assertIn("invalid keel config", err_invalid)

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            path = Path(d) / "state" / "runs.jsonl"
            path.parent.mkdir(parents=True)
            path.write_text("{", encoding="utf-8")
            rc_bad, _, err_bad = run(["capture-verify", config, "--root", d, "--merged-pr", "160"])

        self.assertEqual(rc_bad, 1)
        self.assertIn("invalid ledger", err_bad)

    def test_capture_verify_requires_a_merged_pr_source(self):
        config = _write_config_with_ledger("'true'")
        with tempfile.TemporaryDirectory() as d:
            rc, _, err = run(["capture-verify", config, "--root", d])
        self.assertEqual(rc, 1)
        self.assertIn("provide --merged-pr or --from-transport", err)

    def _ship_applied(self, config, root, pr, *, artifact=None):
        argv = [
            "ship",
            config,
            "--root",
            root,
            "--live",
            "--append-ledger",
            "--pull-request",
            str(pr),
            "--capture-status",
            "applied",
            "--approve-scope",
            "filesystem,git,github",
            "--operator",
            "tester",
        ]
        if artifact is not None:
            argv += ["--capture-artifact", artifact]
        rc, _, _ = run(argv)
        self.assertEqual(rc, 0)

    def test_capture_verify_back_compat_merged_pr_path_passes(self):
        # Legacy offline path: applied capture, no artifact, only --merged-pr.
        # Reconcile is not activated, so the historic pass/fail is preserved.
        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            self._ship_applied(config, d, 160)
            rc, out, _ = run(
                ["capture-verify", config, "--root", d, "--merged-pr", "160", "--json"]
            )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["merged_pr_source"]["source"], "args")
        self.assertNotIn("reconcile", data)

    def test_capture_verify_transport_derivation_catches_omitted_pr(self):
        # The agent only passes PR 160, but the transport says 160 AND 161 merged.
        # 161 has no capture marker, so derivation surfaces the omission.
        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            self._ship_applied(config, d, 160, artifact="artifacts/160.md")
            with patch.object(
                cli.github,
                "merged_prs",
                return_value=_proc(json.dumps([{"number": 160}, {"number": 161}])),
            ):
                rc, out, _ = run(
                    [
                        "capture-verify",
                        config,
                        "--root",
                        d,
                        "--merged-pr",
                        "160",
                        "--from-transport",
                        "--json",
                    ]
                )
        self.assertEqual(rc, 1)
        data = json.loads(out)
        self.assertEqual(data["merged_pr_source"]["source"], "transport")
        types = [f["type"] for f in data["reconcile"]["findings"]]
        self.assertIn("missing-marker", types)
        self.assertIn(161, [f["pr"] for f in data["reconcile"]["findings"]])

    def test_capture_verify_applied_without_artifact_fails_under_reconcile(self):
        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            self._ship_applied(config, d, 160)  # no artifact
            fixture = Path(d) / "merged.json"
            _write_json_fixture(fixture, [{"number": 160}])
            rc, out, _ = run(
                ["capture-verify", config, "--root", d, "--merged-prs-json", str(fixture), "--json"]
            )
        self.assertEqual(rc, 1)
        data = json.loads(out)
        self.assertEqual(data["merged_pr_source"]["source"], "transport-fixture")
        types = [f["type"] for f in data["reconcile"]["findings"]]
        self.assertEqual(types, ["applied-without-artifact"])

    def test_capture_verify_applied_with_artifact_passes_under_reconcile(self):
        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            self._ship_applied(config, d, 160, artifact="artifacts/160.md")
            fixture = Path(d) / "merged.json"
            # A junk entry (no/invalid number) is ignored by the fixture reader.
            _write_json_fixture(fixture, [{"number": 160}, {"note": "no number"}, {"number": 0}])
            rc, out, _ = run(
                ["capture-verify", config, "--root", d, "--merged-prs-json", str(fixture)]
            )
        self.assertEqual(rc, 0)
        self.assertIn("reconcile: ok", out)

    def test_capture_verify_deferred_without_artifact_ok_under_reconcile(self):
        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            rc_ship, _, _ = run(
                [
                    "ship",
                    config,
                    "--root",
                    d,
                    "--live",
                    "--append-ledger",
                    "--pull-request",
                    "160",
                    "--capture-status",
                    "deferred",
                    "--capture-reason",
                    "queued for later",
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                ]
            )
            self.assertEqual(rc_ship, 0)
            fixture = Path(d) / "merged.json"
            _write_json_fixture(fixture, [{"number": 160}])
            rc, out, _ = run(
                ["capture-verify", config, "--root", d, "--merged-prs-json", str(fixture), "--json"]
            )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertTrue(data["reconcile"]["ok"])

    def test_capture_verify_reviewer_count_mismatch_fails(self):
        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            rc_ship, _, _ = run(
                [
                    "ship",
                    config,
                    "--root",
                    d,
                    "--live",
                    "--append-ledger",
                    "--pull-request",
                    "160",
                    "--capture-status",
                    "applied",
                    "--capture-artifact",
                    "artifacts/160.md",
                    "--reviewer-agent",
                    "agent-a",
                    "--reviewer-agent",
                    "agent-b",
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                ]
            )
            self.assertEqual(rc_ship, 0)
            fixture = Path(d) / "merged.json"
            _write_json_fixture(fixture, [{"number": 160}])
            rc, out, _ = run(
                [
                    "capture-verify",
                    config,
                    "--root",
                    d,
                    "--merged-prs-json",
                    str(fixture),
                    "--verdict-count",
                    "160=1",
                    "--json",
                ]
            )
        self.assertEqual(rc, 1)
        data = json.loads(out)
        types = [f["type"] for f in data["reconcile"]["findings"]]
        self.assertEqual(types, ["reviewer-count-mismatch"])

    def test_capture_verify_refuses_to_certify_when_the_transport_failed(self):
        # A gh failure empties the *derived* set, so the union degenerates to exactly
        # the agent's --merged-pr list and the anti-shrink defence this command exists
        # to provide evaporates. It must not render as a clean audit (#630).
        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            self._ship_applied(config, d, 160, artifact="artifacts/160.md")
            with patch.object(cli.github, "merged_prs", return_value=_proc("gh offline", ok=False)):
                rc, out, _ = run(
                    [
                        "capture-verify",
                        config,
                        "--root",
                        d,
                        "--merged-pr",
                        "160",
                        "--from-transport",
                        "--json",
                    ]
                )
        self.assertEqual(rc, 1)
        data = json.loads(out)
        self.assertTrue(data["merged_pr_source"]["transport_failed"])
        self.assertEqual(data["status"], "transport-unavailable")
        self.assertFalse(data["certified"])

    def test_capture_verify_human_output_names_the_failed_transport(self):
        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            self._ship_applied(config, d, 160, artifact="artifacts/160.md")
            with patch.object(cli.github, "merged_prs", return_value=_proc("gh offline", ok=False)):
                rc, out, _ = run(
                    [
                        "capture-verify",
                        config,
                        "--root",
                        d,
                        "--merged-pr",
                        "160",
                        "--from-transport",
                    ]
                )
        self.assertEqual(rc, 1)
        self.assertIn("capture-verify — transport-unavailable", out)
        self.assertIn("transport     : FAILED", out)
        self.assertIn("cannot certify", out)

    def test_capture_verify_transport_empty_with_no_override_errors(self):
        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            with patch.object(cli.github, "merged_prs", return_value=_proc("[]")):
                rc, _, err = run(["capture-verify", config, "--root", d, "--from-transport"])
        self.assertEqual(rc, 1)
        self.assertIn("no merged PRs derived", err)

    def test_capture_verify_transport_bad_json_is_fail_soft(self):
        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            self._ship_applied(config, d, 160, artifact="artifacts/160.md")
            with patch.object(cli.github, "merged_prs", return_value=_proc("not json")):
                rc, out, _ = run(
                    [
                        "capture-verify",
                        config,
                        "--root",
                        d,
                        "--merged-pr",
                        "160",
                        "--from-transport",
                        "--json",
                    ]
                )
        self.assertEqual(rc, 1)
        data = json.loads(out)
        self.assertTrue(data["merged_pr_source"]["transport_failed"])
        self.assertEqual(data["status"], "transport-unavailable")
        self.assertFalse(data["certified"])

    def test_capture_verify_transport_non_list_json_is_fail_soft(self):
        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            self._ship_applied(config, d, 160, artifact="artifacts/160.md")
            with patch.object(cli.github, "merged_prs", return_value=_proc("{}")):
                rc, out, _ = run(
                    [
                        "capture-verify",
                        config,
                        "--root",
                        d,
                        "--merged-pr",
                        "160",
                        "--from-transport",
                        "--json",
                    ]
                )
        self.assertEqual(rc, 1)
        data = json.loads(out)
        self.assertTrue(data["merged_pr_source"]["transport_failed"])
        self.assertEqual(data["status"], "transport-unavailable")
        self.assertFalse(data["certified"])

    def test_capture_verify_merged_since_narrows_search(self):
        captured = {}

        def fake_merged_prs(*, search=None, cwd=None):
            captured["search"] = search
            return _proc(json.dumps([{"number": 160}]))

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            self._ship_applied(config, d, 160, artifact="artifacts/160.md")
            with patch.object(cli.github, "merged_prs", side_effect=fake_merged_prs):
                rc, _, _ = run(
                    [
                        "capture-verify",
                        config,
                        "--root",
                        d,
                        "--from-transport",
                        "--merged-since",
                        "2026-06-01",
                    ]
                )
        self.assertEqual(rc, 0)
        self.assertEqual(captured["search"], "merged:>=2026-06-01")

    def test_capture_verify_human_output_shows_reconcile_findings(self):
        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            self._ship_applied(config, d, 160)  # no artifact
            fixture = Path(d) / "merged.json"
            _write_json_fixture(fixture, [{"number": 160}])
            rc, out, _ = run(
                ["capture-verify", config, "--root", d, "--merged-prs-json", str(fixture)]
            )
        self.assertEqual(rc, 1)
        self.assertIn("merged-PR source: transport-fixture", out)
        self.assertIn("reconcile PR #160", out)
        self.assertIn("applied-without-artifact", out)

    def test_capture_verify_human_output_shows_reconcile_notes(self):
        # The same ledger row as the test above — `applied`, no artifact — but written by
        # a project whose sink is outside the checkout. That is not a missing capture, so
        # it must read as a note and still certify (#1185). Without the note loop the
        # distinction existed only in `--json`, and the human output showed nothing at all.
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as sink:
            config = _write_config_with_ledger(
                "'true'",
                extra_policy_pack_lines=[
                    "  capture:",
                    "    enabled: true",
                    "    mode: extension",
                    "    learning:",
                    "      sink:",
                    "        kind: markdown-dir",
                    f"        path: {_abs_state_path(sink)!r}",
                ],
            )
            self._ship_applied(config, d, 160)  # no artifact: the sink wrote elsewhere
            fixture = Path(d) / "merged.json"
            _write_json_fixture(fixture, [{"number": 160}])
            rc, out, _ = run(
                ["capture-verify", config, "--root", d, "--merged-prs-json", str(fixture)]
            )
        self.assertEqual(rc, 0)
        self.assertIn("note  reconcile PR #160  applied-elsewhere", out)
        self.assertNotIn("applied-without-artifact", out)
        self.assertIn("reconcile: ok", out)

    def test_capture_verify_bad_merged_prs_json_errors(self):
        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            fixture = Path(d) / "merged.json"
            fixture.write_text("{}", encoding="utf-8")
            rc, _, err = run(
                ["capture-verify", config, "--root", d, "--merged-prs-json", str(fixture)]
            )
        self.assertEqual(rc, 1)
        self.assertIn("must contain a JSON array", err)

    def _config_owner_repo_ledger(self):
        return _write_raw(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
            "owner: acme\nrepo: tmp\ngates: [build]\n"
            "knobs:\n  build_gate_cmd: 'true'\n"
            "policy_pack:\n  name: tmp\n  reports:\n"
            "    run_ledger: 'state/runs.jsonl'\n"
        )

    def _write_ledger_record(self, root, pr, *, reviewers):
        record = {
            "schema_version": "keel.run-ledger.v1",
            "record_type": "ship_run",
            "pull_request": {"number": pr},
            "capture": {
                "marker": f"compound-learning: pr={pr} status=applied",
                "artifact": f"artifacts/{pr}.md",
            },
            "actors": {"reviewers": reviewers},
        }
        path = Path(root) / "state" / "runs.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record) + "\n", encoding="utf-8")

    def test_capture_verify_live_verdict_fetch_detects_mismatch(self):
        def fake_run(argv, **kwargs):
            endpoint = argv[-1]
            if endpoint.endswith("/issues/160/comments"):
                return _proc(
                    json.dumps(
                        [
                            [
                                {
                                    "body": "keel.review-verdict.v1\nreviewer: a\nVerdict: LGTM"
                                    "\n\nsrc/keel/evidence.py: ok.",
                                    "author_association": "MEMBER",
                                },
                            ]
                        ]
                    )
                )
            if endpoint.endswith("/pulls/160/reviews"):
                return _proc(json.dumps([[]]))
            return _proc("unexpected endpoint", ok=False)

        with tempfile.TemporaryDirectory() as d:
            config = self._config_owner_repo_ledger()
            self._write_ledger_record(d, 160, reviewers=["agent-a", "agent-b"])
            with (
                patch.object(
                    cli.github, "merged_prs", return_value=_proc(json.dumps([{"number": 160}]))
                ),
                patch("keel.cli.run_argv", side_effect=fake_run),
            ):
                rc, out, _ = run(
                    ["capture-verify", config, "--root", d, "--from-transport", "--json"]
                )
        self.assertEqual(rc, 1)
        data = json.loads(out)
        types = [f["type"] for f in data["reconcile"]["findings"]]
        self.assertEqual(types, ["reviewer-count-mismatch"])
        self.assertEqual(data["reconcile"]["results"][0]["posted_verdicts"], 1)

    def test_capture_verify_live_verdict_fetch_failure_is_advisory(self):
        def fake_run(argv, **kwargs):
            return _proc("gh offline", ok=False)

        with tempfile.TemporaryDirectory() as d:
            config = self._config_owner_repo_ledger()
            self._write_ledger_record(d, 160, reviewers=["agent-a", "agent-b"])
            with (
                patch.object(
                    cli.github, "merged_prs", return_value=_proc(json.dumps([{"number": 160}]))
                ),
                patch("keel.cli.run_argv", side_effect=fake_run),
            ):
                rc, out, _ = run(
                    ["capture-verify", config, "--root", d, "--from-transport", "--json"]
                )
        # Verdict fetch failed for PR 160, so the reviewer cross-check is skipped.
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertIsNone(data["reconcile"]["results"][0]["posted_verdicts"])

    def test_verdict_count_arg_rejects_bad_values(self):
        config = _write_config_with_ledger("'true'")
        with tempfile.TemporaryDirectory() as d:
            for bad in ("noequals", "x=1", "1=y", "0=1", "1=-1"):
                with self.assertRaises(SystemExit) as ctx:
                    run(
                        [
                            "capture-verify",
                            config,
                            "--root",
                            d,
                            "--merged-pr",
                            "1",
                            "--verdict-count",
                            bad,
                        ]
                    )
                self.assertEqual(ctx.exception.code, 2, bad)

    def test_evidence_verify_passes_from_offline_artifacts(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            pr_comments = root / "pr-comments.json"
            issue_comments = root / "issue-comments.json"
            reviews = root / "reviews.json"
            body = root / "body.md"
            _write_json_fixture(
                pr_comments,
                [
                    _trusted_comment("<!-- keel.closure-comment.v1 -->"),
                    _trusted_comment(
                        "keel.review-verdict.v1\nReviewer A LGTM\n"
                        "Verdict: LGTM\n\nsrc/keel/evidence.py: ok."
                    ),
                    _trusted_comment("keel.jury-verdict.v1\nAI Jury verdict: LGTM."),
                ],
            )
            _write_json_fixture(
                issue_comments,
                [
                    _trusted_comment("<!-- keel.closure-comment.v1 -->"),
                ],
            )
            _write_json_fixture(
                reviews,
                [
                    _trusted_comment(
                        "keel.review-verdict.v1\nReviewer B LGTM\n"
                        "Verdict: LGTM\n\nsrc/keel/evidence.py: ok."
                    ),
                ],
            )
            body.write_text("Closes #212", encoding="utf-8")
            rc, out, _ = run(
                [
                    "evidence-verify",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    str(REPO_ROOT),
                    "--pr",
                    "300",
                    "--pr-label",
                    "keel:ship",
                    "--pr-label",
                    "agent:codex",
                    "--reviewers",
                    "2",
                    "--jury",
                    "--pr-comments-json",
                    str(pr_comments),
                    "--issue-comments-json",
                    str(issue_comments),
                    "--pr-reviews-json",
                    str(reviews),
                    "--pr-body-file",
                    str(body),
                    "--json",
                ]
            )

        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["issue"], 212)
        self.assertTrue(data["enforced"])
        self.assertEqual(data["verification"]["status"], "pass")
        self.assertEqual(data["verification"]["counts"]["review_verdict"], 2)

    def _live_1013_fixtures(self, root, *, provenance, labels, ledger_record=True):
        """The observed state of the live PRs #2652/#2653 (issue #1013).

        Branch `fix/2467-slug` (no `issue-<N>`), no posted reviewer verdicts, and a
        ledger recording `gemini:gemini-3.8-flash-high` while the PR carries
        `agent:gemini` / `model:gemini`. ``ledger_record=False`` leaves the ledger
        empty, which is what a hosted runner sees: ``.keel/state/`` is gitignored.
        """
        pr_comments = root / "pr-comments.json"
        issue_comments = root / "issue-comments.json"
        reviews = root / "reviews.json"
        body = root / "body.md"
        ledger_jsonl = root / "ledger.jsonl"
        comments = []
        if provenance:
            comments.append(
                _trusted_comment(
                    artifacts.render_ship_provenance(
                        run_id="RUN-2467",
                        issue=2467,
                        head_sha=SHA_HEAD,
                        implementer_attribution=agents.attribution(
                            "gemini", "gemini-3.8-flash-high"
                        ),
                    )
                )
            )
        _write_json_fixture(pr_comments, comments)
        _write_json_fixture(issue_comments, [])
        reviews.write_text("[]", encoding="utf-8")
        body.write_text("Closes #2467", encoding="utf-8")
        record = {
            "schema_version": "keel.run-ledger.v1",
            "record_type": "ship_run",
            "run_id": "RUN-2467",
            "pull_request": {"number": 2652},
            "issue": {"number": 2467},
            "actors": {
                "implementer": "gemini:gemini-3.8-flash-high",
                "reviewers": [],
                "tester": None,
            },
        }
        ledger_jsonl.write_text(
            json.dumps(record) + "\n" if ledger_record else "", encoding="utf-8"
        )
        argv = [
            "evidence-verify",
            str(PROJECTS / "example-android.yaml"),
            "--root",
            str(REPO_ROOT),
            "--pr",
            "2652",
            "--head-ref",
            "fix/2467-slug",
            "--reviewers",
            "1",
            "--pr-comments-json",
            str(pr_comments),
            "--issue-comments-json",
            str(issue_comments),
            "--pr-reviews-json",
            str(reviews),
            "--pr-body-file",
            str(body),
            "--ledger-jsonl",
            str(ledger_jsonl),
            "--json",
        ]
        for label in labels:
            argv.extend(["--pr-label", label])
        return argv

    def test_live_1013_pr_is_ungated_without_the_provenance_comment(self):
        # The reported regression, replayed as the hosted runner saw it — no ledger:
        # the gate designed to require review disarmed itself exactly when review had
        # not happened.
        with tempfile.TemporaryDirectory() as d:
            argv = self._live_1013_fixtures(
                Path(d),
                provenance=False,
                labels=["agent:gemini", "model:gemini"],
                ledger_record=False,
            )
            _, out, _ = run(argv)

        data = json.loads(out)
        self.assertFalse(data["enforced"])
        self.assertEqual(data["gate"]["reason"], "no-ship-provenance")

    def test_live_1013_pr_is_gated_by_its_own_ship_run_ledger_record(self):
        # Where the ledger *is* readable, this PR's ship_run record arms the gate on its
        # own. `gate_decision` accepted the signal but no caller passed it, so this
        # reported `no-ship-provenance` (docs audit 2026-09-29).
        with tempfile.TemporaryDirectory() as d:
            argv = self._live_1013_fixtures(
                Path(d), provenance=False, labels=["agent:gemini", "model:gemini"]
            )
            rc, out, _ = run(argv)

        data = json.loads(out)
        self.assertTrue(data["enforced"])
        self.assertEqual(data["gate"]["reason"], "ship-run-ledger")
        self.assertEqual(rc, 1)

    def test_live_1013_pr_is_gated_once_the_provenance_comment_exists(self):
        with tempfile.TemporaryDirectory() as d:
            argv = self._live_1013_fixtures(
                Path(d), provenance=True, labels=["agent:gemini", "model:gemini"]
            )
            rc, out, _ = run(argv)

        data = json.loads(out)
        self.assertTrue(data["enforced"])
        self.assertEqual(data["gate"]["reason"], "ship-provenance-comment")
        self.assertEqual(rc, 1)

    def test_live_1013_labels_raise_the_attribution_vocabulary_finding(self):
        with tempfile.TemporaryDirectory() as d:
            argv = self._live_1013_fixtures(
                Path(d), provenance=True, labels=["agent:gemini", "model:gemini"]
            )
            _, out, _ = run(argv)

        data = json.loads(out)
        finding = next(
            f for f in data["verification"]["findings"] if f["id"] == "attribution-vocabulary"
        )
        self.assertEqual(finding["severity"], "major")
        self.assertIn("model:gemini-3", finding["message"])
        self.assertEqual(data["verification"]["status"], "fail")

    def test_evidence_verify_missing_attribution_label_fails_when_gated(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            pr_comments = root / "pr-comments.json"
            issue_comments = root / "issue-comments.json"
            reviews = root / "reviews.json"
            body = root / "body.md"
            _write_json_fixture(
                pr_comments,
                [
                    _trusted_comment("<!-- keel.closure-comment.v1 -->"),
                    _trusted_comment(
                        "keel.review-verdict.v1\nreviewer: a\n"
                        "Verdict: LGTM\n\nsrc/keel/evidence.py: ok."
                    ),
                ],
            )
            _write_json_fixture(
                issue_comments,
                [
                    _trusted_comment("<!-- keel.closure-comment.v1 -->"),
                ],
            )
            reviews.write_text("[]", encoding="utf-8")
            body.write_text("Closes #212", encoding="utf-8")
            rc, out, _ = run(
                [
                    "evidence-verify",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    str(REPO_ROOT),
                    "--pr",
                    "300",
                    "--pr-label",
                    "keel:ship",
                    "--reviewers",
                    "1",
                    "--pr-comments-json",
                    str(pr_comments),
                    "--issue-comments-json",
                    str(issue_comments),
                    "--pr-reviews-json",
                    str(reviews),
                    "--pr-body-file",
                    str(body),
                    "--json",
                ]
            )

        self.assertEqual(rc, 1)
        data = json.loads(out)
        self.assertTrue(data["enforced"])
        self.assertEqual(data["verification"]["status"], "fail")
        self.assertTrue(
            any(f["id"] == "attribution-label" for f in data["verification"]["findings"])
        )

    def _run_distinct_vendor_verify(self, *, flag, vendor_b, config=None):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            pr_comments = root / "pr-comments.json"
            issue_comments = root / "issue-comments.json"
            reviews = root / "reviews.json"
            _write_json_fixture(
                pr_comments,
                [
                    _trusted_comment("<!-- keel.closure-comment.v1 -->"),
                    _trusted_comment(
                        "keel.review-verdict.v1\nreviewer: a\nvendor: claude\nVerdict: LGTM"
                        "\n\nsrc/keel/evidence.py: ok."
                    ),
                ],
            )
            _write_json_fixture(
                issue_comments,
                [
                    _trusted_comment("<!-- keel.closure-comment.v1 -->"),
                ],
            )
            _write_json_fixture(
                reviews,
                [
                    _trusted_comment(
                        f"keel.review-verdict.v1\nreviewer: b\nvendor: {vendor_b}\nVerdict: LGTM"
                        "\n\nsrc/keel/evidence.py: ok."
                    ),
                ],
            )
            argv = [
                "evidence-verify",
                config or str(PROJECTS / "example-android.yaml"),
                "--root",
                str(REPO_ROOT),
                "--pr",
                "300",
                "--pr-label",
                "keel:ship",
                "--pr-label",
                "agent:claude",
                "--reviewers",
                "2",
                "--pr-comments-json",
                str(pr_comments),
                "--issue-comments-json",
                str(issue_comments),
                "--pr-reviews-json",
                str(reviews),
                "--json",
            ]
            if flag:
                argv.append("--require-distinct-vendors")
            return run(argv)

    def test_evidence_verify_require_distinct_vendors_flag_blocks_duplicates(self):
        rc, out, _ = self._run_distinct_vendor_verify(flag=True, vendor_b="claude")
        data = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertEqual(data["verification"]["status"], "fail")
        self.assertTrue(
            any(f["id"] == "review-vendor-distinctness" for f in data["verification"]["findings"])
        )

    def test_evidence_verify_require_distinct_vendors_flag_passes_distinct(self):
        rc, out, _ = self._run_distinct_vendor_verify(flag=True, vendor_b="codex")
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(data["verification"]["status"], "pass")

    def test_evidence_verify_duplicate_vendors_pass_without_flag(self):
        rc, out, _ = self._run_distinct_vendor_verify(flag=False, vendor_b="claude")
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(data["verification"]["status"], "pass")

    def test_evidence_verify_reads_distinct_vendors_from_config_not_only_the_flag(self):
        # `evidence_require_distinct_vendors: true` is a safety-*tightening* setting an
        # operator turns on deliberately, and its only path into the run was a wire no
        # test exercised — every fixture left it at the default, so `=False` was a green
        # mutation (#633). Drive it from config with no flag.
        config = _write_raw(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: develop\n"
            "repo: acme/example\ngates: [build]\nknobs:\n  build_gate_cmd: 'true'\n"
            "  evidence_require_distinct_vendors: true\n"
        )
        rc, out, _ = self._run_distinct_vendor_verify(flag=False, vendor_b="claude", config=config)
        data = json.loads(out)

        self.assertEqual(rc, 1)
        self.assertEqual(data["verification"]["status"], "fail")
        self.assertTrue(
            any(f["id"] == "review-vendor-distinctness" for f in data["verification"]["findings"])
        )

    def test_evidence_verify_reads_the_gate_label_from_config_not_only_the_flag(self):
        # Same shape for `evidence_gate_label`: the tests proved the *default* reached
        # `evidence`, never that an operator's override did. A PR carrying only the
        # configured label must arm the gate, and one carrying only the built-in default
        # must not.
        config = _write_raw(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: develop\n"
            "repo: acme/example\ngates: [build]\nknobs:\n  build_gate_cmd: 'true'\n"
            "  evidence_gate_label: 'acme:reviewed'\n"
        )

        def _gate(label):
            with tempfile.TemporaryDirectory() as d:
                empty = Path(d) / "empty.json"
                _write_json_fixture(empty, [])
                rc, out, _ = run(
                    [
                        "evidence-verify",
                        config,
                        "--root",
                        str(REPO_ROOT),
                        "--pr",
                        "300",
                        "--pr-label",
                        label,
                        "--reviewers",
                        "1",
                        "--pr-comments-json",
                        str(empty),
                        "--issue-comments-json",
                        str(empty),
                        "--pr-reviews-json",
                        str(empty),
                        "--json",
                    ]
                )
            return json.loads(out)["gate"]["enforced"]

        self.assertTrue(_gate("acme:reviewed"))
        self.assertFalse(_gate("keel:ship"))

    def test_evidence_verify_enforces_closure_fidelity_against_ledger(self):
        from keel import closure, ledger

        record = {
            "schema_version": "keel.run-ledger.v1",
            "record_type": "ship_run",
            "target": "issue #212",
            "actors": {"implementer": "codex", "reviewers": [], "tester": "codex"},
            "pull_request": {"number": 300},
            "changes": {"file_count": 1, "files": ["src/keel/evidence.py"]},
            "capture": {"status": "applied"},
            "run_id": "RUN-212",
            "run_context": {
                "host_agent": "codex",
                "transport": "gh",
                "profile": "standard",
                "jury_mode": "off",
                "consent": {"status": "approved", "scopes": ["git"]},
            },
        }
        canonical = closure.render_closure_comment(record)
        tampered = canonical.replace("codex", "intruder")
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            pr_comments = root / "pr-comments.json"
            issue_comments = root / "issue-comments.json"
            reviews = root / "reviews.json"
            body = root / "body.md"
            ledger_jsonl = root / "ledger.jsonl"
            ledger_jsonl.write_text(ledger.encode_record(record), encoding="utf-8")
            _write_json_fixture(pr_comments, [_trusted_comment(tampered)])
            _write_json_fixture(issue_comments, [_trusted_comment(canonical)])
            reviews.write_text("[]", encoding="utf-8")
            body.write_text("Closes #212", encoding="utf-8")
            args = [
                "evidence-verify",
                str(PROJECTS / "example-android.yaml"),
                "--root",
                str(REPO_ROOT),
                "--pr",
                "300",
                "--pr-label",
                "keel:ship",
                "--pr-label",
                "agent:codex",
                "--reviewers",
                "1",
                "--deferral",
                "review",
                "--pr-comments-json",
                str(pr_comments),
                "--issue-comments-json",
                str(issue_comments),
                "--pr-reviews-json",
                str(reviews),
                "--pr-body-file",
                str(body),
                "--ledger-jsonl",
                str(ledger_jsonl),
                "--json",
            ]
            rc_fail, out_fail, _ = run(args)
            # The matching canonical body on the PR passes (fidelity satisfied).
            _write_json_fixture(pr_comments, [_trusted_comment(canonical)])
            rc_ok, out_ok, _ = run(args)

        data_fail = json.loads(out_fail)
        self.assertEqual(rc_fail, 1)
        self.assertEqual(data_fail["verification"]["status"], "fail")
        self.assertIn("closure-comment-pr", data_fail["verification"]["missing"])
        pr_result = next(
            item
            for item in data_fail["verification"]["results"]
            if item["id"] == "closure-comment-pr"
        )
        self.assertEqual(
            pr_result["reason"],
            "closure comment does not match the ship_run ledger record",
        )
        data_ok = json.loads(out_ok)
        self.assertEqual(rc_ok, 0)
        self.assertEqual(data_ok["verification"]["status"], "pass")

    def test_evidence_verify_invalid_ledger_jsonl_reports_error(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            bad = root / "ledger.jsonl"
            bad.write_text("{not json", encoding="utf-8")
            rc, _, err = run(
                [
                    "evidence-verify",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    str(REPO_ROOT),
                    "--pr",
                    "300",
                    "--pr-label",
                    "keel:ship",
                    "--reviewers",
                    "1",
                    "--pr-comments-json",
                    _write_raw("[]"),
                    "--issue-comments-json",
                    _write_raw("[]"),
                    "--pr-reviews-json",
                    _write_raw("[]"),
                    "--pr-body-file",
                    _write_raw("Closes #212"),
                    "--ledger-jsonl",
                    str(bad),
                    "--json",
                ]
            )
        self.assertEqual(rc, 1)
        self.assertIn("invalid run ledger", err)

    def test_evidence_verify_rejects_body_and_assessment_as_evidence(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            pr_comments = root / "pr-comments.json"
            issue_comments = root / "issue-comments.json"
            reviews = root / "reviews.json"
            body = root / "body.md"
            pr_comments.write_text(
                json.dumps(
                    [
                        {"body": "### \U0001f6a2 keel ship\nReviewer verdict LGTM"},
                    ]
                ),
                encoding="utf-8",
            )
            issue_comments.write_text("[]", encoding="utf-8")
            reviews.write_text("[]", encoding="utf-8")
            body.write_text(
                "Closes #212\n<!-- keel.closure-comment.v1 -->\n"
                "keel.review-verdict.v1\nVerdict: LGTM\n\nsrc/keel/evidence.py: ok.",
                encoding="utf-8",
            )
            rc, out, _ = run(
                [
                    "evidence-verify",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    str(REPO_ROOT),
                    "--pr",
                    "300",
                    "--pr-label",
                    "keel:ship",
                    "--reviewers",
                    "1",
                    "--pr-comments-json",
                    str(pr_comments),
                    "--issue-comments-json",
                    str(issue_comments),
                    "--pr-reviews-json",
                    str(reviews),
                    "--pr-body-file",
                    str(body),
                    "--json",
                ]
            )

        self.assertEqual(rc, 1)
        data = json.loads(out)
        self.assertEqual(data["verification"]["status"], "fail")
        self.assertEqual(data["verification"]["counts"]["review_verdict"], 0)
        self.assertEqual(
            data["verification"]["missing"],
            [
                "closure-comment-pr",
                "closure-comment-issue",
                "review-verdict-1",
            ],
        )

    def test_evidence_verify_ship_assessment_arms_gate_without_evidence(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            pr_comments = root / "pr-comments.json"
            issue_comments = root / "issue-comments.json"
            reviews = root / "reviews.json"
            body = root / "body.md"
            _write_json_fixture(
                pr_comments,
                [
                    {
                        "author_association": "NONE",
                        "user": {"login": "github-actions[bot]"},
                        "body": "### \U0001f6a2 keel ship\nstatus: pass",
                    },
                ],
            )
            issue_comments.write_text("[]", encoding="utf-8")
            reviews.write_text("[]", encoding="utf-8")
            body.write_text("Closes #322", encoding="utf-8")
            rc, out, _ = run(
                [
                    "evidence-verify",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    str(REPO_ROOT),
                    "--pr",
                    "324",
                    "--reviewers",
                    "2",
                    "--head-ref",
                    "issue-322-reveal",
                    "--changed-file",
                    "website/index.html",
                    "--changed-file",
                    "website/site.webmanifest",
                    "--changed-file",
                    "website/workspace.css",
                    "--pr-comments-json",
                    str(pr_comments),
                    "--issue-comments-json",
                    str(issue_comments),
                    "--pr-reviews-json",
                    str(reviews),
                    "--pr-body-file",
                    str(body),
                    "--json",
                ]
            )

        self.assertEqual(rc, 1)
        data = json.loads(out)
        self.assertTrue(data["enforced"])
        self.assertEqual(data["gate"]["reason"], "ship-assessment-comment")
        self.assertEqual(data["verification"]["status"], "fail")
        self.assertEqual(
            data["verification"]["missing"],
            [
                "closure-comment-pr",
                "closure-comment-issue",
                "review-verdict-1",
                "review-verdict-2",
            ],
        )

    def test_evidence_verify_human_output_and_dry_run(self):
        rc, out, _ = run(
            [
                "evidence-verify",
                str(PROJECTS / "example-android.yaml"),
                "--root",
                str(REPO_ROOT),
                "--pr",
                "300",
                "--pr-label",
                "keel:ship",
                "--dry-run",
                "--pr-comments-json",
                _write_raw("[]"),
                "--issue-comments-json",
                _write_raw("[]"),
                "--pr-reviews-json",
                _write_raw("[]"),
            ]
        )

        self.assertEqual(rc, 0)
        self.assertIn("keel evidence-verify", out)
        self.assertIn("required      : 0", out)

    def test_evidence_verify_waiting_human_output_has_wait_markers(self):
        rc, out, _ = run(
            [
                "evidence-verify",
                str(PROJECTS / "example-android.yaml"),
                "--root",
                str(REPO_ROOT),
                "--pr",
                "300",
                "--pr-label",
                "keel:ship",
                "--pr-label",
                "agent:codex",
                "--reviewers",
                "2",
                "--phase",
                "pre-merge",
                "--pr-comments-json",
                _write_raw("[]"),
                "--issue-comments-json",
                _write_raw("[]"),
                "--pr-reviews-json",
                _write_raw("[]"),
            ]
        )

        self.assertEqual(rc, 2)
        self.assertIn("keel evidence-verify — waiting  PR #300", out)
        self.assertIn("WAIT  review-verdict-1", out)
        self.assertIn("WAIT  review-verdict-2", out)

    def test_evidence_verify_prints_a_stale_insubstantial_verdict_as_a_note(self):
        comments = [
            {
                "body": (
                    "keel.review-verdict.v1\nreviewer: alice\nhead: oldsha\n\nVerdict: LGTM\n"
                ),
                "author_association": "OWNER",
                "created_at": "2026-10-01T10:00:00Z",
            },
            {
                "body": (
                    "keel.review-verdict.v1\nreviewer: bob\nhead: abc123\n\n"
                    "Verdict: LGTM\n\nChecked `src/keel/evidence.py`.\n"
                ),
                "author_association": "OWNER",
                "created_at": "2026-10-01T11:00:00Z",
            },
        ]
        rc, out, err = run(
            [
                "evidence-verify",
                str(PROJECTS / "example-android.yaml"),
                "--root",
                str(REPO_ROOT),
                "--pr",
                "300",
                "--head-sha",
                "abc123",
                "--pr-label",
                "keel:ship",
                "--pr-label",
                "agent:codex",
                "--reviewers",
                "1",
                "--no-jury",
                "--phase",
                "pre-merge",
                "--pr-comments-json",
                _write_raw(json.dumps(comments)),
                "--issue-comments-json",
                _write_raw("[]"),
                "--pr-reviews-json",
                _write_raw("[]"),
            ]
        )

        self.assertNotEqual(rc, 1, err)
        self.assertIn("NOTE  review-verdict-insubstantial:", out)
        self.assertIn("earlier head", out)

    def test_evidence_verify_fail_human_output_has_fail_markers(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            pr_comments = root / "pr-comments.json"
            issue_comments = root / "issue-comments.json"
            reviews = root / "reviews.json"
            _write_json_fixture(
                pr_comments,
                [
                    _trusted_comment("<!-- keel.closure-comment.v1 -->"),
                    _trusted_comment(
                        "keel.review-verdict.v1\nreviewer: a\n"
                        "Verdict: LGTM\n\nsrc/keel/evidence.py: ok."
                    ),
                ],
            )
            _write_json_fixture(
                issue_comments,
                [
                    _trusted_comment("<!-- keel.closure-comment.v1 -->"),
                ],
            )
            reviews.write_text("[]", encoding="utf-8")
            rc, out, _ = run(
                [
                    "evidence-verify",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    str(REPO_ROOT),
                    "--pr",
                    "300",
                    "--pr-label",
                    "keel:ship",  # Missing agent attribution label
                    "--reviewers",
                    "1",
                    "--pr-comments-json",
                    str(pr_comments),
                    "--issue-comments-json",
                    str(issue_comments),
                    "--pr-reviews-json",
                    str(reviews),
                ]
            )

        self.assertEqual(rc, 1)
        self.assertIn("keel evidence-verify — fail  PR #300", out)
        self.assertIn("FAIL", out)

    def test_evidence_verify_enforces_from_ship_branch_without_label(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            pr_comments = root / "pr-comments.json"
            issue_comments = root / "issue-comments.json"
            reviews = root / "reviews.json"
            _write_json_fixture(
                pr_comments,
                [
                    _trusted_comment("<!-- keel.closure-comment.v1 -->"),
                    _trusted_comment(
                        "keel.review-verdict.v1\nreviewer: a\n"
                        "Verdict: LGTM\n\nsrc/keel/evidence.py: ok."
                    ),
                ],
            )
            _write_json_fixture(
                issue_comments,
                [
                    _trusted_comment("<!-- keel.closure-comment.v1 -->"),
                ],
            )
            reviews.write_text("[]", encoding="utf-8")
            rc, out, _ = run(
                [
                    "evidence-verify",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    str(REPO_ROOT),
                    "--pr",
                    "300",
                    "--reviewers",
                    "1",
                    "--pr-label",
                    "agent:claude",
                    "--head-ref",
                    "fix/issue-266-evidence-arming",
                    "--pr-comments-json",
                    str(pr_comments),
                    "--issue-comments-json",
                    str(issue_comments),
                    "--pr-reviews-json",
                    str(reviews),
                    "--json",
                ]
            )

        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertTrue(data["enforced"])
        self.assertEqual(data["gate"]["reason"], "ship-branch")
        self.assertEqual(data["verification"]["status"], "pass")

    def test_evidence_verify_waiver_label_is_the_disarm_path(self):
        rc, out, _ = run(
            [
                "evidence-verify",
                str(PROJECTS / "example-android.yaml"),
                "--root",
                str(REPO_ROOT),
                "--pr",
                "300",
                "--head-ref",
                "fix/issue-266-evidence-arming",
                "--pr-label",
                "keel:evidence-waived",
                "--pr-comments-json",
                _write_raw("[]"),
                "--issue-comments-json",
                _write_raw("[]"),
                "--pr-reviews-json",
                _write_raw("[]"),
                "--json",
            ]
        )

        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertFalse(data["enforced"])
        self.assertTrue(data["gate"]["waived"])
        self.assertEqual(data["gate"]["reason"], "operator-waiver-label")
        self.assertEqual(data["verification"]["required_count"], 0)

    def test_evidence_verify_waiver_human_output_reports_note(self):
        rc, out, _ = run(
            [
                "evidence-verify",
                str(PROJECTS / "example-android.yaml"),
                "--root",
                str(REPO_ROOT),
                "--pr",
                "300",
                "--head-ref",
                "fix/issue-266-evidence-arming",
                "--pr-label",
                "keel:evidence-waived",
                "--pr-comments-json",
                _write_raw("[]"),
                "--issue-comments-json",
                _write_raw("[]"),
                "--pr-reviews-json",
                _write_raw("[]"),
            ]
        )

        self.assertEqual(rc, 0)
        self.assertIn("enforced      : false (operator-waiver-label)", out)
        self.assertIn("required      : 0", out)
        self.assertIn("note          : evidence gate disarmed by operator waiver label", out)

    def test_evidence_verify_hand_authored_pr_without_provenance_is_ungated(self):
        rc, out, _ = run(
            [
                "evidence-verify",
                str(PROJECTS / "example-android.yaml"),
                "--root",
                str(REPO_ROOT),
                "--pr",
                "300",
                "--head-ref",
                "docs/readme-polish",
                "--pr-comments-json",
                _write_raw("[]"),
                "--issue-comments-json",
                _write_raw("[]"),
                "--pr-reviews-json",
                _write_raw("[]"),
            ]
        )

        self.assertEqual(rc, 0)
        self.assertIn("enforced      : false (no-ship-provenance)", out)
        self.assertIn("required      : 0", out)
        self.assertIn("note          : evidence gate not enforced", out)

    def test_evidence_verify_require_armed_fails_an_unarmed_gate(self):
        # Without this the check exits 0 having verified nothing, so a green
        # required check cannot be told apart from one that never evaluated.
        rc, out, _ = run(
            [
                "evidence-verify",
                str(PROJECTS / "example-android.yaml"),
                "--root",
                str(REPO_ROOT),
                "--pr",
                "300",
                "--head-ref",
                "docs/readme-polish",
                "--require-armed",
                "--pr-comments-json",
                _write_raw("[]"),
                "--issue-comments-json",
                _write_raw("[]"),
                "--pr-reviews-json",
                _write_raw("[]"),
            ]
        )

        self.assertEqual(rc, 1)
        self.assertIn("enforced      : false (no-ship-provenance)", out)
        self.assertIn("FAIL  gate-unarmed", out)

    def test_evidence_verify_require_armed_still_honours_operator_waiver(self):
        rc, out, _ = run(
            [
                "evidence-verify",
                str(PROJECTS / "example-android.yaml"),
                "--root",
                str(REPO_ROOT),
                "--pr",
                "300",
                "--head-ref",
                "fix/issue-266-evidence-arming",
                "--pr-label",
                "keel:evidence-waived",
                "--require-armed",
                "--pr-comments-json",
                _write_raw("[]"),
                "--issue-comments-json",
                _write_raw("[]"),
                "--pr-reviews-json",
                _write_raw("[]"),
            ]
        )

        self.assertEqual(rc, 0)
        self.assertIn("enforced      : false (operator-waiver-label)", out)
        self.assertNotIn("gate-unarmed", out)

    def test_evidence_verify_pre_merge_phase_omits_closure_requirements(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pr_comments = root / "pr.json"
            body = root / "body.md"
            # No closure comments anywhere: they are an s11 artifact, and this is
            # the gate that authorizes the s10 merge that precedes s11.
            _write_json_fixture(
                pr_comments,
                [
                    _trusted_comment(
                        "keel.review-verdict.v1\nReviewer A LGTM\n"
                        "Verdict: LGTM\n\nsrc/keel/evidence.py: ok."
                    ),
                ],
            )
            body.write_text("Closes #212", encoding="utf-8")
            rc, out, _ = run(
                [
                    "evidence-verify",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    str(REPO_ROOT),
                    "--pr",
                    "300",
                    "--pr-label",
                    "keel:ship",
                    "--pr-label",
                    "agent:codex",
                    "--reviewers",
                    "1",
                    "--no-jury",
                    "--phase",
                    "pre-merge",
                    "--pr-comments-json",
                    str(pr_comments),
                    "--issue-comments-json",
                    _write_raw("[]"),
                    "--pr-reviews-json",
                    _write_raw("[]"),
                    "--pr-body-file",
                    str(body),
                    "--json",
                ]
            )

        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["verification"]["phase"], "pre-merge")
        self.assertEqual(data["verification"]["status"], "pass")
        self.assertEqual(data["contract"]["phase"], "pre-merge")
        self.assertEqual(
            [item["id"] for item in data["contract"]["active_required"]],
            ["review-verdict-1"],
        )
        self.assertEqual(
            [item["id"] for item in data["verification"]["results"]],
            ["review-verdict-1"],
        )

    def test_evidence_verify_phase_appears_in_human_output(self):
        rc, out, _ = run(
            [
                "evidence-verify",
                str(PROJECTS / "example-android.yaml"),
                "--root",
                str(REPO_ROOT),
                "--pr",
                "300",
                "--head-ref",
                "docs/readme-polish",
                "--phase",
                "post-merge",
                "--pr-comments-json",
                _write_raw("[]"),
                "--issue-comments-json",
                _write_raw("[]"),
                "--pr-reviews-json",
                _write_raw("[]"),
            ]
        )

        self.assertEqual(rc, 0)
        self.assertIn("phase         : post-merge", out)

    def test_evidence_verify_fixture_keeps_explicit_issue(self):
        rc, out, _ = run(
            [
                "evidence-verify",
                str(PROJECTS / "example-android.yaml"),
                "--root",
                str(REPO_ROOT),
                "--pr",
                "300",
                "--issue",
                "99",
                "--dry-run",
                "--pr-comments-json",
                _write_raw("[]"),
                "--issue-comments-json",
                _write_raw("[]"),
                "--pr-reviews-json",
                _write_raw("[]"),
                "--pr-body-file",
                _write_raw("Closes #212"),
                "--json",
            ]
        )

        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["issue"], 99)

    def test_evidence_verify_fixture_uses_explicit_issue_without_body_infer(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            pr_comments = root / "pr-comments.json"
            issue_comments = root / "issue-comments.json"
            reviews = root / "reviews.json"
            body = root / "body.md"
            _write_json_fixture(
                pr_comments,
                [
                    _trusted_comment("<!-- keel.closure-comment.v1 -->"),
                    _trusted_comment(
                        "keel.review-verdict.v1\nreviewer: a\n"
                        "Verdict: LGTM\n\nsrc/keel/evidence.py: ok."
                    ),
                    _trusted_comment(
                        "keel.review-verdict.v1\nreviewer: b\n"
                        "Verdict: LGTM\n\nsrc/keel/evidence.py: ok."
                    ),
                ],
            )
            _write_json_fixture(
                issue_comments,
                [
                    _trusted_comment("<!-- keel.closure-comment.v1 -->"),
                ],
            )
            reviews.write_text("[]", encoding="utf-8")
            body.write_text("Closes #212", encoding="utf-8")
            rc, out, _ = run(
                [
                    "evidence-verify",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    str(REPO_ROOT),
                    "--pr",
                    "300",
                    "--issue",
                    "99",
                    "--reviewers",
                    "2",
                    "--pr-label",
                    "agent:claude",
                    "--pr-comments-json",
                    str(pr_comments),
                    "--issue-comments-json",
                    str(issue_comments),
                    "--pr-reviews-json",
                    str(reviews),
                    "--pr-body-file",
                    str(body),
                    "--json",
                ]
            )

        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["issue"], 99)
        self.assertEqual(data["verification"]["status"], "pass")

    def test_evidence_verify_human_output_lists_missing_and_deferrals(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            pr_comments = root / "pr-comments.json"
            issue_comments = root / "issue-comments.json"
            reviews = root / "reviews.json"
            _write_json_fixture(
                pr_comments,
                [
                    _trusted_comment("<!-- keel.closure-comment.v1 -->"),
                ],
            )
            issue_comments.write_text("[]", encoding="utf-8")
            reviews.write_text("[]", encoding="utf-8")
            rc, out, _ = run(
                [
                    "evidence-verify",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    str(REPO_ROOT),
                    "--pr",
                    "300",
                    "--pr-label",
                    "keel:ship",
                    "--reviewers",
                    "1",
                    "--deferral",
                    "review",
                    "--pr-comments-json",
                    str(pr_comments),
                    "--issue-comments-json",
                    str(issue_comments),
                    "--pr-reviews-json",
                    str(reviews),
                ]
            )

        self.assertEqual(rc, 1)
        self.assertIn("missing       : closure-comment-issue", out)
        self.assertIn("review-verdict-1 (deferred)", out)

    def test_evidence_verify_reports_config_and_artifact_errors(self):
        rc_missing, _, err_missing = run(
            [
                "evidence-verify",
                "/no/such.yaml",
                "--pr",
                "1",
                "--json",
            ]
        )
        self.assertEqual(rc_missing, 1)
        self.assertIn("no such config", err_missing)

        rc_invalid, _, err_invalid = run(
            [
                "evidence-verify",
                _write_raw("extends: keel\n"),
                "--pr",
                "1",
                "--json",
            ]
        )
        self.assertEqual(rc_invalid, 1)
        self.assertIn("invalid keel config", err_invalid)

        with tempfile.TemporaryDirectory() as d:
            bad_json = Path(d) / "bad.json"
            bad_json.write_text("{}", encoding="utf-8")
            rc_bad, _, err_bad = run(
                [
                    "evidence-verify",
                    str(PROJECTS / "example-android.yaml"),
                    "--pr",
                    "1",
                    "--pr-comments-json",
                    str(bad_json),
                ]
            )
        self.assertEqual(rc_bad, 1)
        self.assertIn("must contain a JSON array of objects", err_bad)

        rc_repo, _, err_repo = run(
            [
                "evidence-verify",
                _write_config("'true'"),
                "--pr",
                "1",
            ]
        )
        self.assertEqual(rc_repo, 1)
        self.assertIn("project config must define owner and repo", err_repo)

    def test_evidence_verify_live_fetch_uses_gh_artifacts(self):
        calls = []

        def fake_run(argv, **_kw):
            calls.append(argv)
            endpoint = argv[-1]
            if endpoint.endswith("/pulls/300"):
                return _proc(
                    json.dumps(
                        {
                            "body": "Closes #212",
                            "head": {"sha": "abc123", "ref": "fix/issue-266-evidence-arming"},
                            "labels": [{"name": "keel:ship"}, {"name": "agent:claude"}],
                        }
                    )
                )
            if endpoint.endswith("/pulls/300/files"):
                return _proc(
                    json.dumps(
                        [
                            [{"filename": "src/keel/evidence.py"}],
                        ]
                    )
                )
            if endpoint.endswith("/issues/300/comments"):
                return _proc(
                    json.dumps(
                        [
                            _trusted_comment("<!-- keel.closure-comment.v1 -->"),
                            _trusted_comment(
                                "keel.review-verdict.v1\nreviewer: a\nvendor: claude\n"
                                "head: abc123\nVerdict: LGTM"
                                "\n\nsrc/keel/evidence.py: ok."
                            ),
                        ]
                    )
                )
            if endpoint.endswith("/pulls/300/reviews"):
                return _proc(
                    json.dumps(
                        [
                            {
                                "body": (
                                    "keel.review-verdict.v1\nreviewer: b\nvendor: codex\n"
                                    "Verdict: LGTM\n\nsrc/keel/evidence.py: ok."
                                ),
                                "commit_id": "abc123",
                                "author_association": "MEMBER",
                            },
                        ]
                    )
                )
            if endpoint.endswith("/issues/212/comments"):
                return _proc(
                    json.dumps(
                        [
                            _trusted_comment("<!-- keel.closure-comment.v1 -->"),
                        ]
                    )
                )
            return _proc("unexpected endpoint", ok=False)

        with patch("keel.cli.run_argv", side_effect=fake_run):
            rc, out, _ = run(
                [
                    "evidence-verify",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    str(REPO_ROOT),
                    "--pr",
                    "300",
                    "--reviewers",
                    "2",
                    "--json",
                ]
            )

        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["verification"]["status"], "pass")
        self.assertTrue(data["enforced"])
        self.assertEqual(data["pr_labels"], ["keel:ship", "agent:claude"])
        self.assertEqual(data["head_sha"], "abc123")
        self.assertEqual(data["changed_files"], ["src/keel/evidence.py"])
        self.assertTrue(any(argv[:3] == ["gh", "api", "--paginate"] for argv in calls))

    def test_evidence_verify_live_fetch_derives_tier3_requirements(self):
        def fake_run(argv, **_kw):
            endpoint = argv[-1]
            if endpoint.endswith("/pulls/300"):
                return _proc(
                    json.dumps(
                        {
                            "body": "Closes #212",
                            "head": {"sha": "abc123"},
                            "labels": [{"name": "keel:ship"}],
                        }
                    )
                )
            if endpoint.endswith("/pulls/300/files"):
                return _proc(
                    json.dumps(
                        [
                            [{"filename": ".github/workflows/keel-ship.yml"}],
                        ]
                    )
                )
            if endpoint.endswith("/issues/300/comments"):
                return _proc(
                    json.dumps(
                        [
                            _trusted_comment("<!-- keel.closure-comment.v1 -->"),
                            _trusted_comment(
                                "keel.review-verdict.v1\nreviewer: a\nvendor: claude\n"
                                "head: abc123\nVerdict: LGTM"
                                "\n\nsrc/keel/evidence.py: ok."
                            ),
                            _trusted_comment(
                                "keel.review-verdict.v1\nreviewer: b\nvendor: codex\n"
                                "head: abc123\nVerdict: LGTM"
                                "\n\nsrc/keel/evidence.py: ok."
                            ),
                        ]
                    )
                )
            if endpoint.endswith("/pulls/300/reviews"):
                return _proc("[]")
            if endpoint.endswith("/issues/212/comments"):
                return _proc(
                    json.dumps(
                        [
                            _trusted_comment("<!-- keel.closure-comment.v1 -->"),
                        ]
                    )
                )
            return _proc("unexpected endpoint", ok=False)

        with patch("keel.cli.run_argv", side_effect=fake_run):
            rc, out, _ = run(
                [
                    "evidence-verify",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    str(REPO_ROOT),
                    "--pr",
                    "300",
                    "--json",
                ]
            )

        self.assertEqual(rc, 1)
        data = json.loads(out)
        self.assertEqual(data["changed_files"], [".github/workflows/keel-ship.yml"])
        self.assertEqual(
            data["verification"]["missing"],
            [
                "review-verdict-3",
                "jury-verdict",
            ],
        )

    def test_evidence_verify_offline_changed_files_and_head_sha(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            pr_comments = root / "pr-comments.json"
            issue_comments = root / "issue-comments.json"
            reviews = root / "reviews.json"
            body = root / "body.md"
            _write_json_fixture(
                pr_comments,
                [
                    _trusted_comment("<!-- keel.closure-comment.v1 -->"),
                    _trusted_comment(
                        "keel.review-verdict.v1\nreviewer: a\nvendor: claude\nhead: abc123\n"
                        "Verdict: LGTM"
                        "\n\nsrc/keel/evidence.py: ok."
                    ),
                    _trusted_comment(
                        "keel.review-verdict.v1\nreviewer: b\nvendor: codex\nhead: abc123\n"
                        "Verdict: LGTM"
                        "\n\nsrc/keel/evidence.py: ok."
                    ),
                    _trusted_comment(
                        "keel.review-verdict.v1\nreviewer: c\nvendor: agy\nhead: abc123\n"
                        "Verdict: LGTM"
                        "\n\nsrc/keel/evidence.py: ok."
                    ),
                    _trusted_comment("keel.jury-verdict.v1\nhead: abc123\nAI Jury verdict: LGTM."),
                ],
            )
            _write_json_fixture(
                issue_comments,
                [
                    _trusted_comment("<!-- keel.closure-comment.v1 -->"),
                ],
            )
            reviews.write_text("[]", encoding="utf-8")
            body.write_text("Closes #212", encoding="utf-8")
            rc, out, _ = run(
                [
                    "evidence-verify",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    str(REPO_ROOT),
                    "--pr",
                    "300",
                    "--pr-label",
                    "keel:ship",
                    "--pr-label",
                    "agent:claude",
                    "--changed-file",
                    ".github/workflows/keel-ship.yml",
                    "--head-sha",
                    "abc123",
                    "--pr-comments-json",
                    str(pr_comments),
                    "--issue-comments-json",
                    str(issue_comments),
                    "--pr-reviews-json",
                    str(reviews),
                    "--pr-body-file",
                    str(body),
                    "--json",
                ]
            )

        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["verification"]["required_count"], 6)
        self.assertEqual(data["verification"]["status"], "pass")

    def test_evidence_verify_live_fetch_uses_explicit_issue_without_body_infer(self):
        calls = []

        def fake_run(argv, **_kw):
            calls.append(argv)
            endpoint = argv[-1]
            if endpoint.endswith("/pulls/300"):
                return _proc(
                    json.dumps(
                        {
                            "body": "Closes #212",
                            "labels": [{"name": "keel:ship"}, {"name": "agent:claude"}],
                        }
                    )
                )
            if endpoint.endswith("/pulls/300/files"):
                return _proc(
                    json.dumps(
                        [
                            [{"filename": "src/keel/evidence.py"}],
                        ]
                    )
                )
            if endpoint.endswith("/issues/300/comments"):
                return _proc(
                    json.dumps(
                        [
                            _trusted_comment("<!-- keel.closure-comment.v1 -->"),
                            _trusted_comment(
                                "keel.review-verdict.v1\nvendor: claude\n"
                                "Verdict: LGTM\nReviewer A LGTM"
                                "\n\nsrc/keel/evidence.py: ok."
                            ),
                            _trusted_comment(
                                "keel.review-verdict.v1\nvendor: codex\n"
                                "Verdict: LGTM\nReviewer B LGTM"
                                "\n\nsrc/keel/evidence.py: ok."
                            ),
                        ]
                    )
                )
            if endpoint.endswith("/pulls/300/reviews"):
                return _proc("[]")
            if endpoint.endswith("/issues/99/comments"):
                return _proc(
                    json.dumps(
                        [
                            _trusted_comment("<!-- keel.closure-comment.v1 -->"),
                        ]
                    )
                )
            return _proc("unexpected endpoint", ok=False)

        with patch("keel.cli.run_argv", side_effect=fake_run):
            rc, out, _ = run(
                [
                    "evidence-verify",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    str(REPO_ROOT),
                    "--pr",
                    "300",
                    "--issue",
                    "99",
                    "--reviewers",
                    "2",
                    "--json",
                ]
            )

        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["issue"], 99)
        self.assertTrue(any("/issues/99/comments" in argv[-1] for argv in calls))
        self.assertFalse(any("/issues/212/comments" in argv[-1] for argv in calls))

    def test_evidence_verify_reports_live_gh_errors_and_bad_shapes(self):
        def failing_run(_argv, **_kw):
            return _proc("no auth", ok=False)

        with patch("keel.cli.run_argv", side_effect=failing_run):
            rc_fail, _, err_fail = run(
                [
                    "evidence-verify",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    str(REPO_ROOT),
                    "--pr",
                    "300",
                ]
            )
        self.assertEqual(rc_fail, 1)
        self.assertIn("gh api repos/berkayturanci/example-android/pulls/300 failed", err_fail)

        def bad_object_run(argv, **_kw):
            endpoint = argv[-1]
            if endpoint.endswith("/pulls/300"):
                return _proc("[]")
            return _proc("[]")

        with patch("keel.cli.run_argv", side_effect=bad_object_run):
            rc_obj, _, err_obj = run(
                [
                    "evidence-verify",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    str(REPO_ROOT),
                    "--pr",
                    "300",
                ]
            )
        self.assertEqual(rc_obj, 1)
        self.assertIn("did not return a JSON object", err_obj)

        def bad_list_run(argv, **_kw):
            endpoint = argv[-1]
            if endpoint.endswith("/pulls/300"):
                return _proc(json.dumps({"body": ""}))
            return _proc("{}")

        with patch("keel.cli.run_argv", side_effect=bad_list_run):
            rc_list, _, err_list = run(
                [
                    "evidence-verify",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    str(REPO_ROOT),
                    "--pr",
                    "300",
                ]
            )
        self.assertEqual(rc_list, 1)
        self.assertIn("did not return a JSON array", err_list)

        def failing_paginated_run(argv, **_kw):
            endpoint = argv[-1]
            if endpoint.endswith("/pulls/300"):
                return _proc(json.dumps({"body": ""}))
            return _proc("page failed", ok=False)

        with patch("keel.cli.run_argv", side_effect=failing_paginated_run):
            rc_page, _, err_page = run(
                [
                    "evidence-verify",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    str(REPO_ROOT),
                    "--pr",
                    "300",
                ]
            )
        self.assertEqual(rc_page, 1)
        self.assertIn("page failed", err_page)

    def test_evidence_verify_live_fetch_allows_missing_linked_issue(self):
        calls = []

        def fake_run(argv, **_kw):
            calls.append(argv)
            endpoint = argv[-1]
            if endpoint.endswith("/pulls/300"):
                return _proc(
                    json.dumps(
                        {
                            "body": "Refs #212",
                            "labels": [{"name": "keel:ship"}],
                        }
                    )
                )
            if endpoint.endswith("/pulls/300/files"):
                return _proc(
                    json.dumps(
                        [
                            [{"filename": "src/keel/evidence.py"}],
                        ]
                    )
                )
            return _proc("[]")

        with patch("keel.cli.run_argv", side_effect=fake_run):
            rc, out, _ = run(
                [
                    "evidence-verify",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    str(REPO_ROOT),
                    "--pr",
                    "300",
                    "--json",
                ]
            )

        self.assertEqual(rc, 1)
        data = json.loads(out)
        self.assertIsNone(data["issue"])
        self.assertFalse(any("/issues/212/comments" in argv[-1] for argv in calls))

    def test_evidence_verify_without_gate_label_is_not_enforced(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            pr_comments = root / "pr-comments.json"
            issue_comments = root / "issue-comments.json"
            reviews = root / "reviews.json"
            pr_comments.write_text("[]", encoding="utf-8")
            issue_comments.write_text("[]", encoding="utf-8")
            reviews.write_text("[]", encoding="utf-8")
            rc, out, _ = run(
                [
                    "evidence-verify",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    str(REPO_ROOT),
                    "--pr",
                    "300",
                    "--reviewers",
                    "2",
                    "--pr-comments-json",
                    str(pr_comments),
                    "--issue-comments-json",
                    str(issue_comments),
                    "--pr-reviews-json",
                    str(reviews),
                    "--json",
                ]
            )

        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertFalse(data["enforced"])
        self.assertEqual(data["gate_label"], "keel:ship")
        self.assertEqual(data["pr_labels"], [])
        self.assertEqual(data["verification"]["status"], "pass")
        self.assertEqual(data["verification"]["required_count"], 0)

    def test_evidence_verify_without_provenance_human_output_reports_reason(self):
        rc, out, _ = run(
            [
                "evidence-verify",
                str(PROJECTS / "example-android.yaml"),
                "--root",
                str(REPO_ROOT),
                "--pr",
                "300",
                "--reviewers",
                "1",
                "--pr-comments-json",
                _write_raw("[]"),
                "--issue-comments-json",
                _write_raw("[]"),
                "--pr-reviews-json",
                _write_raw("[]"),
            ]
        )

        self.assertEqual(rc, 0)
        self.assertIn("enforced      : false", out)
        self.assertIn("no-ship-provenance", out)

    def test_evidence_verify_with_label_is_fail_closed(self):
        rc, out, _ = run(
            [
                "evidence-verify",
                str(PROJECTS / "example-android.yaml"),
                "--root",
                str(REPO_ROOT),
                "--pr",
                "300",
                "--pr-label",
                "keel:ship",
                "--reviewers",
                "1",
                "--pr-comments-json",
                _write_raw("[]"),
                "--issue-comments-json",
                _write_raw("[]"),
                "--pr-reviews-json",
                _write_raw("[]"),
                "--json",
            ]
        )

        self.assertEqual(rc, 1)
        data = json.loads(out)
        self.assertTrue(data["enforced"])
        self.assertEqual(data["verification"]["status"], "fail")
        # Fail for the right reason: the gate is enforced and reports the
        # missing evidence, not an unrelated error.
        self.assertGreaterEqual(data["verification"]["required_count"], 1)
        self.assertTrue(data["verification"]["missing"])

    def test_evidence_verify_gate_label_override(self):
        rc, out, _ = run(
            [
                "evidence-verify",
                str(PROJECTS / "example-android.yaml"),
                "--root",
                str(REPO_ROOT),
                "--pr",
                "300",
                "--pr-label",
                "ship-me",
                "--gate-label",
                "ship-me",
                "--reviewers",
                "1",
                "--pr-comments-json",
                _write_raw("[]"),
                "--issue-comments-json",
                _write_raw("[]"),
                "--pr-reviews-json",
                _write_raw("[]"),
                "--json",
            ]
        )

        self.assertEqual(rc, 1)
        data = json.loads(out)
        self.assertEqual(data["gate_label"], "ship-me")
        self.assertTrue(data["enforced"])
        self.assertEqual(data["pr_labels"], ["ship-me"])

    def test_label_names_handles_absent_and_malformed_labels(self):
        # A live PR payload may omit `labels`, send null, or carry malformed
        # entries; _label_names must degrade to a clean list of name strings.
        self.assertEqual(cli._label_names(None), [])
        self.assertEqual(cli._label_names("nope"), [])
        self.assertEqual(
            cli._label_names([{"name": "keel:ship"}, {"no_name": 1}, "x", {"name": 7}]),
            ["keel:ship"],
        )


def _scope_ledger(declared_files, *, pr=300):
    record = {
        "schema_version": "keel.run-ledger.v1",
        "record_type": "ship_run",
        "pull_request": {"number": pr},
        "changes": {"file_count": 1, "files": ["a.py"]},
        "declared": {"file_count": len(declared_files), "files": list(declared_files)},
    }
    return ledger.encode_record(record)


class TestScopeVerify(unittest.TestCase):
    def _run(self, *, ledger_text, changed, deferral=None):
        with tempfile.TemporaryDirectory() as d:
            ledger_jsonl = Path(d) / "ledger.jsonl"
            ledger_jsonl.write_text(ledger_text, encoding="utf-8")
            argv = [
                "scope-verify",
                str(PROJECTS / "example-android.yaml"),
                "--root",
                str(REPO_ROOT),
                "--pr",
                "300",
                "--dry-run",
                "--ledger-jsonl",
                str(ledger_jsonl),
                "--json",
            ]
            for path in changed:
                argv += ["--changed-file", path]
            if deferral is not None:
                argv += ["--deferral", deferral]
            return run(argv)

    def test_in_scope_diff_passes(self):
        rc, out, _ = self._run(ledger_text=_scope_ledger(["a.py"]), changed=["a.py"])
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(data["verification"]["status"], "pass")
        self.assertEqual(data["verification"]["scope_creep"], [])

    def test_scope_creep_fails_and_lists_unexpected_file(self):
        rc, out, _ = self._run(
            ledger_text=_scope_ledger(["a.py"]), changed=["a.py", "unrelated.py"]
        )
        data = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertEqual(data["verification"]["status"], "fail")
        self.assertEqual(data["verification"]["scope_creep"], ["unrelated.py"])

    def test_docs_paths_are_exempt(self):
        rc, out, _ = self._run(
            ledger_text=_scope_ledger(["a.py"]),
            changed=["a.py", "docs/keel/cli.md"],
        )
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(data["verification"]["status"], "pass")
        self.assertEqual(data["verification"]["docs_exempt"], ["docs/keel/cli.md"])

    def test_no_declared_record_is_advisory_pass(self):
        rc, out, _ = self._run(ledger_text="", changed=["a.py", "x.py"])
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertTrue(data["verification"]["advisory"])
        self.assertEqual(data["verification"]["note"], "no declared scope recorded")

    def test_scope_waived_deferral_is_honored(self):
        rc, out, _ = self._run(
            ledger_text=_scope_ledger(["a.py"]),
            changed=["a.py", "unrelated.py"],
            deferral="scope-waived",
        )
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(data["verification"]["status"], "pass")
        self.assertTrue(data["verification"]["waived"])

    def test_human_output_lists_creep_and_docs(self):
        with tempfile.TemporaryDirectory() as d:
            ledger_jsonl = Path(d) / "ledger.jsonl"
            ledger_jsonl.write_text(_scope_ledger(["a.py"]), encoding="utf-8")
            rc, out, _ = run(
                [
                    "scope-verify",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    str(REPO_ROOT),
                    "--pr",
                    "300",
                    "--dry-run",
                    "--ledger-jsonl",
                    str(ledger_jsonl),
                    "--changed-file",
                    "a.py",
                    "--changed-file",
                    "docs/x.md",
                    "--changed-file",
                    "unrelated.py",
                ]
            )
        self.assertEqual(rc, 1)
        self.assertIn("keel scope-verify — fail", out)
        self.assertIn("scope-creep   : unrelated.py", out)
        self.assertIn("docs-exempt   : docs/x.md", out)

    def test_human_output_advisory_note(self):
        with tempfile.TemporaryDirectory() as d:
            ledger_jsonl = Path(d) / "ledger.jsonl"
            ledger_jsonl.write_text("", encoding="utf-8")
            rc, out, _ = run(
                [
                    "scope-verify",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    str(REPO_ROOT),
                    "--pr",
                    "300",
                    "--dry-run",
                    "--ledger-jsonl",
                    str(ledger_jsonl),
                    "--changed-file",
                    "a.py",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertIn("note          : no declared scope recorded", out)

    def test_human_output_waived_note(self):
        with tempfile.TemporaryDirectory() as d:
            ledger_jsonl = Path(d) / "ledger.jsonl"
            ledger_jsonl.write_text(_scope_ledger(["a.py"]), encoding="utf-8")
            rc, out, _ = run(
                [
                    "scope-verify",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    str(REPO_ROOT),
                    "--pr",
                    "300",
                    "--dry-run",
                    "--ledger-jsonl",
                    str(ledger_jsonl),
                    "--changed-file",
                    "a.py",
                    "--changed-file",
                    "unrelated.py",
                    "--deferral",
                    "scope-waived",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertIn("note          : scope creep waived by operator deferral", out)

    def test_human_output_clean_in_scope_pass(self):
        with tempfile.TemporaryDirectory() as d:
            ledger_jsonl = Path(d) / "ledger.jsonl"
            ledger_jsonl.write_text(_scope_ledger(["a.py"]), encoding="utf-8")
            rc, out, _ = run(
                [
                    "scope-verify",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    str(REPO_ROOT),
                    "--pr",
                    "300",
                    "--dry-run",
                    "--ledger-jsonl",
                    str(ledger_jsonl),
                    "--changed-file",
                    "a.py",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertIn("keel scope-verify — pass", out)
        self.assertIn("in-scope      : 1 file(s)", out)
        self.assertNotIn("scope-creep", out)

    def test_reads_configured_ledger_under_root_when_no_fixture(self):
        # With no --ledger-jsonl, scope-verify reads the configured run ledger
        # under --root; a fresh root has no ledger → advisory pass.
        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(
                [
                    "scope-verify",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    d,
                    "--pr",
                    "300",
                    "--dry-run",
                    "--changed-file",
                    "a.py",
                    "--json",
                ]
            )
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertTrue(data["verification"]["advisory"])

    def test_invalid_ledger_reports_error(self):
        with tempfile.TemporaryDirectory() as d:
            bad = Path(d) / "ledger.jsonl"
            bad.write_text("{not json", encoding="utf-8")
            rc, _, err = run(
                [
                    "scope-verify",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    str(REPO_ROOT),
                    "--pr",
                    "300",
                    "--dry-run",
                    "--ledger-jsonl",
                    str(bad),
                    "--changed-file",
                    "a.py",
                    "--json",
                ]
            )
        self.assertEqual(rc, 1)
        self.assertIn("invalid run ledger", err)

    def test_missing_config_reports_error(self):
        rc, _, err = run(
            [
                "scope-verify",
                "no-such.yaml",
                "--pr",
                "300",
                "--dry-run",
                "--changed-file",
                "a.py",
            ]
        )
        self.assertEqual(rc, 1)
        self.assertIn("no such config", err)

    def test_invalid_config_reports_error(self):
        bad = _write_raw("extends: keel\nbase_branch: main\ngates: [build]\n")
        rc, _, err = run(
            [
                "scope-verify",
                bad,
                "--pr",
                "300",
                "--dry-run",
                "--changed-file",
                "a.py",
            ]
        )
        self.assertEqual(rc, 1)

    def test_artifact_value_error_reports(self):
        # A live (non-dry-run, no-fixture) fetch on a config missing owner/repo
        # raises ValueError from _owner_repo and is surfaced cleanly.
        bad = _write_raw(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
            'repo: tmp\ngates: [build]\nknobs:\n  build_gate_cmd: "true"\n'
        )
        rc, _, err = run(
            [
                "scope-verify",
                bad,
                "--root",
                str(REPO_ROOT),
                "--pr",
                "300",
                "--json",
            ]
        )
        self.assertEqual(rc, 1)
        self.assertIn("owner and repo", err)


def _consent_ledger(*, status="approved", scopes, pr=300):
    record = {
        "schema_version": "keel.run-ledger.v1",
        "record_type": "ship_run",
        "pull_request": {"number": pr},
        "run_context": {"consent": {"status": status, "scopes": list(scopes)}},
    }
    return ledger.encode_record(record)


def _delegation_line(
    *,
    pr: int | None = None,
    cluster: str = "c1",
    scopes=("filesystem", "git", "github"),
    head_sha: str | None = None,
    **extra,
) -> str:
    """A live swarm run's consent_delegation record (#1400): its ``delegated`` event, or
    with ``pr`` the ``pull_request`` event of ``cluster``'s pull request."""
    delegation = {
        "swarm_id": "swarm-1",
        "clusters": ["c1", "c2"],
        "scopes": list(scopes),
        "operator": "alice",
        "source": "flag",
        "mode": "explicit",
        "delegated_at": "2026-10-01T09:00:00Z",
    }
    pull_request = (
        None
        if pr is None
        else {
            "cluster": cluster,
            "number": pr,
            "branch": f"swarm/swarm-1/{cluster}",
            "head_sha": head_sha or f"head-{cluster}",
            "url": f"https://github.com/o/r/pull/{pr}",
        }
    )
    record = ledger.build_consent_delegation_record(
        delegation, recorded_at="2026-10-01T09:30:00Z", pull_request=pull_request
    )
    return ledger.encode_record({**record, **extra})


class TestConsentVerify(unittest.TestCase):
    def _run_offline(self, *, ledger_text, effects, json_out=True):
        with tempfile.TemporaryDirectory() as d:
            ledger_jsonl = Path(d) / "ledger.jsonl"
            ledger_jsonl.write_text(ledger_text, encoding="utf-8")
            argv = [
                "consent-verify",
                str(PROJECTS / "example-android.yaml"),
                "--root",
                str(REPO_ROOT),
                "--pr",
                "300",
                "--offline",
                "--ledger-jsonl",
                str(ledger_jsonl),
            ]
            argv += effects
            if json_out:
                argv += ["--json"]
            return run(argv)

    def test_merged_pr_with_only_git_scope_fails_naming_merge(self):
        rc, out, _ = self._run_offline(
            ledger_text=_consent_ledger(scopes=["git"]),
            effects=["--pr-exists", "--merged"],
        )
        data = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertEqual(data["reconcile"]["verdict"], "fail")
        effects = {finding["effect"] for finding in data["reconcile"]["uncovered"]}
        self.assertIn("merged", effects)
        merged = next(f for f in data["reconcile"]["uncovered"] if f["effect"] == "merged")
        self.assertIn("mutation merged not covered by approved consent scopes", merged["message"])

    def test_merged_pr_with_git_and_github_passes(self):
        rc, out, _ = self._run_offline(
            ledger_text=_consent_ledger(scopes=["git", "github"]),
            effects=["--pr-exists", "--merged", "--commented", "--labeled"],
        )
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(data["reconcile"]["verdict"], "pass")
        self.assertEqual(data["reconcile"]["uncovered"], [])

    def test_no_consent_record_is_advisory(self):
        rc, out, _ = self._run_offline(ledger_text="", effects=["--pr-exists", "--merged"])
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(data["reconcile"]["verdict"], "advisory")
        self.assertFalse(data["reconcile"]["has_consent_record"])

    def test_json_payload_includes_scope_effect_table(self):
        rc, out, _ = self._run_offline(
            ledger_text=_consent_ledger(scopes=["git", "github"]),
            effects=["--pr-exists"],
        )
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(data["scope_effect_table"]["pr_exists"], ["git", "github"])
        self.assertEqual(data["scope_effect_table"]["merged"], ["github"])

    def test_human_output_fail_lists_uncovered(self):
        rc, out, _ = self._run_offline(
            ledger_text=_consent_ledger(scopes=["git"]),
            effects=["--pr-exists", "--merged"],
            json_out=False,
        )
        self.assertEqual(rc, 1)
        self.assertIn("keel consent-verify — fail", out)
        self.assertIn("consent record : present", out)
        self.assertIn("mutation merged not covered", out)

    def test_human_output_pass(self):
        rc, out, _ = self._run_offline(
            ledger_text=_consent_ledger(scopes=["git", "github"]),
            effects=["--pr-exists", "--merged"],
            json_out=False,
        )
        self.assertEqual(rc, 0)
        self.assertIn("keel consent-verify — pass", out)
        self.assertIn("all observed mutations covered", out)

    def test_human_output_advisory(self):
        rc, out, _ = self._run_offline(ledger_text="", effects=["--pr-exists"], json_out=False)
        self.assertEqual(rc, 0)
        self.assertIn("keel consent-verify — advisory", out)
        self.assertIn("consent record : absent (advisory)", out)

    def test_reads_configured_ledger_under_root_when_no_fixture(self):
        # No --ledger-jsonl: reads the configured ledger under --root; a fresh
        # root has no ledger → advisory.
        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(
                [
                    "consent-verify",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    d,
                    "--pr",
                    "300",
                    "--offline",
                    "--pr-exists",
                    "--merged",
                    "--json",
                ]
            )
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(data["reconcile"]["verdict"], "advisory")

    def test_live_transport_observation_fails_on_uncovered_merge(self):
        def fake_run(argv, **kwargs):
            endpoint = argv[-1]
            if endpoint.endswith("/pulls/300"):
                return _proc(json.dumps({"merged": True, "labels": [{"name": "keel:ship"}]}))
            if endpoint.endswith("/issues/300/comments"):
                return _proc(json.dumps([[{"body": "hi"}]]))
            return _proc("unexpected endpoint", ok=False)

        with tempfile.TemporaryDirectory() as d:
            ledger_jsonl = Path(d) / "ledger.jsonl"
            ledger_jsonl.write_text(_consent_ledger(scopes=["git"]), encoding="utf-8")
            with patch("keel.cli.run_argv", side_effect=fake_run):
                rc, out, _ = run(
                    [
                        "consent-verify",
                        str(PROJECTS / "example-android.yaml"),
                        "--root",
                        d,
                        "--pr",
                        "300",
                        "--ledger-jsonl",
                        str(ledger_jsonl),
                        "--json",
                    ]
                )
        data = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertEqual(data["reconcile"]["verdict"], "fail")
        self.assertEqual(
            set(data["reconcile"]["observed_effects"]),
            {"pr_exists", "comment", "merged", "label"},
        )

    def test_live_transport_observation_passes_with_full_scopes(self):
        def fake_run(argv, **kwargs):
            endpoint = argv[-1]
            if endpoint.endswith("/pulls/300"):
                return _proc(json.dumps({"merged": False, "labels": []}))
            if endpoint.endswith("/issues/300/comments"):
                return _proc(json.dumps([[]]))
            return _proc("unexpected endpoint", ok=False)

        with tempfile.TemporaryDirectory() as d:
            ledger_jsonl = Path(d) / "ledger.jsonl"
            ledger_jsonl.write_text(_consent_ledger(scopes=["git", "github"]), encoding="utf-8")
            with patch("keel.cli.run_argv", side_effect=fake_run):
                rc, out, _ = run(
                    [
                        "consent-verify",
                        str(PROJECTS / "example-android.yaml"),
                        "--root",
                        d,
                        "--pr",
                        "300",
                        "--ledger-jsonl",
                        str(ledger_jsonl),
                        "--json",
                    ]
                )
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(data["reconcile"]["verdict"], "pass")
        self.assertEqual(data["reconcile"]["observed_effects"], ["pr_exists"])

    # #1400: a swarm cluster's pull request has the consent its live run delegated.

    def test_a_swarm_cluster_pr_reads_the_consent_its_run_delegated(self):
        text = (
            _delegation_line() + _delegation_line(pr=301, cluster="c2") + _delegation_line(pr=300)
        )
        rc, out, _ = self._run_offline(
            ledger_text=text, effects=["--pr-exists", "--head-sha", "head-c1"]
        )
        data = json.loads(out)
        self.assertEqual(rc, 0, out)
        self.assertEqual(data["consent_source"], "consent_delegation")
        self.assertIsNone(data["delegation_refused"])
        self.assertEqual(data["reconcile"]["verdict"], "pass")
        self.assertEqual(data["reconcile"]["approved_scopes"], ["filesystem", "git", "github"])
        delegation = data["delegation"]
        self.assertEqual(
            {k: delegation[k] for k in ("operator", "swarm_id", "cluster")},
            {"operator": "alice", "swarm_id": "swarm-1", "cluster": "c1"},
        )
        self.assertEqual((delegation["pull_request"], delegation["pushed_head"]), (300, "head-c1"))

    def test_the_delegated_scopes_are_reconciled_like_a_ship_runs(self):
        rc, out, _ = self._run_offline(
            ledger_text=_delegation_line(pr=300, scopes=["git"]),
            effects=["--pr-exists", "--head-sha", "head-c1"],
        )
        data = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertEqual(data["reconcile"]["verdict"], "fail")
        self.assertEqual(data["reconcile"]["uncovered"][0]["missing_scopes"], ["github"])

    def test_a_moved_or_unknown_head_gets_no_delegated_consent(self):
        for extra, said in (
            (["--head-sha", "force-pushed"], "the pull request's head moved since the worker"),
            ([], "the pull request's current head is unknown"),
        ):
            with self.subTest(extra=extra):
                rc, out, _ = self._run_offline(
                    ledger_text=_delegation_line(pr=300), effects=["--pr-exists", *extra]
                )
                data = json.loads(out)
                self.assertEqual(rc, 0)
                self.assertIsNone(data["consent_source"])
                self.assertIsNone(data["delegation"])
                self.assertEqual(data["reconcile"]["verdict"], "advisory")
                self.assertIn(said, str(data.get("delegation_refused")))

    def test_human_output_says_who_delegated_and_why_it_did_not_apply(self):
        rc, out, _ = self._run_offline(
            ledger_text=_delegation_line(pr=300),
            effects=["--pr-exists", "--head-sha", "head-c1"],
            json_out=False,
        )
        self.assertEqual(rc, 0)
        self.assertIn("consent record : present", out)
        self.assertIn(
            "delegated by   : alice (flag, 2026-10-01T09:00:00Z) to swarm swarm-1 cluster c1 "
            "at head-c1",
            out,
        )
        self.assertNotIn("not applied", out)
        rc, out, _ = self._run_offline(
            ledger_text=_delegation_line(pr=300),
            effects=["--pr-exists", "--head-sha", "other"],
            json_out=False,
        )
        self.assertIn("consent record : absent (advisory)", out)
        self.assertIn("delegation     : not applied — the pull request's head moved", out)
        self.assertNotIn("delegated by", out)
        rc, out, _ = self._run_offline(
            ledger_text=_consent_ledger(scopes=["git", "github"]),
            effects=["--pr-exists"],
            json_out=False,
        )
        self.assertNotIn("delegated by", out)
        self.assertNotIn("not applied", out)

    def test_the_configured_ledger_is_read_for_delegations_too(self):
        config_path = str(PROJECTS / "example-android.yaml")
        with tempfile.TemporaryDirectory() as d:
            path = ledger.resolve_path(d, cli.cfg.load_config(config_path))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(_delegation_line(pr=300), encoding="utf-8")
            rc, out, _ = run(
                [
                    "consent-verify",
                    config_path,
                    "--root",
                    d,
                    "--pr",
                    "300",
                    "--offline",
                    "--pr-exists",
                    "--head-sha",
                    "head-c1",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.loads(out)["consent_source"], "consent_delegation")

    def test_live_binds_the_delegation_to_the_pull_requests_head(self):
        fork = {"sha": "head-c1", "ref": "swarm/swarm-1/c1", "repo": {"full_name": "evil/r"}}
        for number, head, source in (
            # The honest pull request: the number keel recorded, at the head it pushed.
            (300, {"sha": "head-c1", "ref": "swarm/swarm-1/c1"}, "consent_delegation"),
            # The same pull request after a force-push.
            (300, {"sha": "force-pushed", "ref": "swarm/swarm-1/c1"}, None),
            # A fork's pull request with a swarm-shaped branch name, even at the same sha.
            (301, fork, None),
            (300, {"sha": "  "}, None),
            (300, "head-c1", None),
        ):
            pull = {"merged": False, "labels": [], "head": head}

            def fake_run(argv, pull=pull, number=number, **kwargs):
                endpoint = argv[-1]
                if endpoint.endswith(f"/pulls/{number}"):
                    return _proc(json.dumps(pull))
                if endpoint.endswith(f"/issues/{number}/comments"):
                    return _proc(json.dumps([[]]))
                return _proc("unexpected endpoint", ok=False)

            with self.subTest(number=number, head=head), tempfile.TemporaryDirectory() as d:
                ledger_jsonl = Path(d) / "ledger.jsonl"
                ledger_jsonl.write_text(
                    _delegation_line() + _delegation_line(pr=300), encoding="utf-8"
                )
                with patch("keel.cli.run_argv", side_effect=fake_run):
                    rc, out, _ = run(
                        [
                            "consent-verify",
                            str(PROJECTS / "example-android.yaml"),
                            "--root",
                            d,
                            "--pr",
                            str(number),
                            "--ledger-jsonl",
                            str(ledger_jsonl),
                            "--json",
                        ]
                    )
                self.assertEqual(rc, 0, out)
                self.assertEqual(json.loads(out)["consent_source"], source)

    def test_live_transport_failure_surfaces_error(self):
        with tempfile.TemporaryDirectory() as d:
            with patch("keel.cli.run_argv", return_value=_proc("gh offline", ok=False)):
                rc, _, err = run(
                    [
                        "consent-verify",
                        str(PROJECTS / "example-android.yaml"),
                        "--root",
                        d,
                        "--pr",
                        "300",
                        "--json",
                    ]
                )
        self.assertEqual(rc, 1)
        self.assertIn("gh api", err)

    def test_invalid_ledger_reports_error(self):
        with tempfile.TemporaryDirectory() as d:
            bad = Path(d) / "ledger.jsonl"
            bad.write_text("{not json", encoding="utf-8")
            rc, _, err = run(
                [
                    "consent-verify",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    str(REPO_ROOT),
                    "--pr",
                    "300",
                    "--offline",
                    "--ledger-jsonl",
                    str(bad),
                    "--pr-exists",
                    "--json",
                ]
            )
        self.assertEqual(rc, 1)
        self.assertIn("invalid run ledger", err)

    def test_missing_config_reports_error(self):
        rc, _, err = run(
            [
                "consent-verify",
                "no-such.yaml",
                "--pr",
                "300",
                "--offline",
                "--pr-exists",
            ]
        )
        self.assertEqual(rc, 1)
        self.assertIn("no such config", err)

    def test_invalid_config_reports_error(self):
        bad = _write_raw("extends: keel\nbase_branch: main\ngates: [build]\n")
        rc, _, err = run(
            [
                "consent-verify",
                bad,
                "--pr",
                "300",
                "--offline",
                "--pr-exists",
            ]
        )
        self.assertEqual(rc, 1)

    def test_live_observation_missing_owner_repo_reports(self):
        bad = _write_raw(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
            'repo: tmp\ngates: [build]\nknobs:\n  build_gate_cmd: "true"\n'
        )
        rc, _, err = run(
            [
                "consent-verify",
                bad,
                "--root",
                str(REPO_ROOT),
                "--pr",
                "300",
                "--json",
            ]
        )
        self.assertEqual(rc, 1)
        self.assertIn("owner and repo", err)


def _close_ledger(*, action="merge", issue=8):
    record = {
        "schema_version": "keel.run-ledger.v1",
        "record_type": "ship_run",
        "issue": {"number": issue},
        "pull_request": {"number": 300},
        "assessment": {"merge": {"action": action, "reason": "r"}},
    }
    return ledger.encode_record(record)


class TestCloseReconcile(unittest.TestCase):
    def _run_offline(self, *, ledger_text, flags, issues=("8",), json_out=True):
        with tempfile.TemporaryDirectory() as d:
            ledger_jsonl = Path(d) / "ledger.jsonl"
            ledger_jsonl.write_text(ledger_text, encoding="utf-8")
            argv = [
                "close-reconcile",
                str(PROJECTS / "example-android.yaml"),
                "--root",
                str(REPO_ROOT),
                "--offline",
                "--ledger-jsonl",
                str(ledger_jsonl),
            ]
            for number in issues:
                argv += ["--issue", number]
            argv += flags
            if json_out:
                argv += ["--json"]
            return run(argv)

    def test_premature_close_is_flagged(self):
        rc, out, _ = self._run_offline(
            ledger_text=_close_ledger(action="defer"),
            flags=["--closed"],
        )
        data = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertEqual(data["reconcile"]["verdict"], "flagged")
        self.assertEqual(data["reconcile"]["findings"][0]["finding"], "premature-close")

    def test_premature_status_done_is_flagged(self):
        rc, out, _ = self._run_offline(
            ledger_text="",
            flags=["--status-done"],
        )
        data = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertEqual(data["reconcile"]["findings"][0]["finding"], "premature-status-done")

    def test_consistent_closed_with_merge_record(self):
        rc, out, _ = self._run_offline(
            ledger_text=_close_ledger(action="merge"),
            flags=["--closed", "--status-done"],
        )
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(data["reconcile"]["verdict"], "ok")
        self.assertEqual(data["reconcile"]["findings"], [])

    def test_open_not_done_is_ok(self):
        rc, out, _ = self._run_offline(ledger_text="", flags=[])
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(data["reconcile"]["verdict"], "ok")

    def test_json_payload_includes_done_label(self):
        rc, out, _ = self._run_offline(
            ledger_text=_close_ledger(action="merge"),
            flags=["--closed"],
        )
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(data["done_label"], "status:done")

    def test_human_output_flag_lists_findings(self):
        rc, out, _ = self._run_offline(
            ledger_text=_close_ledger(action="defer"),
            flags=["--closed"],
            json_out=False,
        )
        self.assertEqual(rc, 1)
        self.assertIn("keel close-reconcile — flagged", out)
        self.assertIn("FLAG", out)
        self.assertIn("closed but no ship_run", out)

    def test_human_output_ok(self):
        rc, out, _ = self._run_offline(
            ledger_text=_close_ledger(action="merge"),
            flags=["--closed"],
            json_out=False,
        )
        self.assertEqual(rc, 0)
        self.assertIn("keel close-reconcile — ok", out)
        self.assertIn("all observed issues consistent", out)

    def test_reads_configured_ledger_under_root_when_no_fixture(self):
        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(
                [
                    "close-reconcile",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    d,
                    "--offline",
                    "--issue",
                    "8",
                    "--closed",
                    "--json",
                ]
            )
        data = json.loads(out)
        # Fresh root has no ledger → no record → premature-close flagged.
        self.assertEqual(rc, 1)
        self.assertEqual(data["reconcile"]["verdict"], "flagged")

    def test_live_observation_flags_premature_close(self):
        def fake_run(argv, **kwargs):
            endpoint = argv[-1]
            if endpoint.endswith("/issues/8"):
                return _proc(json.dumps({"state": "closed", "labels": [{"name": "status:done"}]}))
            return _proc("unexpected endpoint", ok=False)

        with tempfile.TemporaryDirectory() as d:
            ledger_jsonl = Path(d) / "ledger.jsonl"
            ledger_jsonl.write_text(_close_ledger(action="defer"), encoding="utf-8")
            with patch("keel.cli.run_argv", side_effect=fake_run):
                rc, out, _ = run(
                    [
                        "close-reconcile",
                        str(PROJECTS / "example-android.yaml"),
                        "--root",
                        d,
                        "--issue",
                        "8",
                        "--ledger-jsonl",
                        str(ledger_jsonl),
                        "--json",
                    ]
                )
        data = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertEqual(data["reconcile"]["verdict"], "flagged")
        self.assertTrue(data["reconcile"]["issues"][0]["closed"])
        self.assertTrue(data["reconcile"]["issues"][0]["status_done"])

    def test_live_observation_passes_with_merge_record(self):
        def fake_run(argv, **kwargs):
            endpoint = argv[-1]
            if endpoint.endswith("/issues/8"):
                return _proc(json.dumps({"state": "open", "labels": []}))
            return _proc("unexpected endpoint", ok=False)

        with tempfile.TemporaryDirectory() as d:
            ledger_jsonl = Path(d) / "ledger.jsonl"
            ledger_jsonl.write_text(_close_ledger(action="merge"), encoding="utf-8")
            with patch("keel.cli.run_argv", side_effect=fake_run):
                rc, out, _ = run(
                    [
                        "close-reconcile",
                        str(PROJECTS / "example-android.yaml"),
                        "--root",
                        d,
                        "--issue",
                        "8",
                        "--ledger-jsonl",
                        str(ledger_jsonl),
                        "--json",
                    ]
                )
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(data["reconcile"]["verdict"], "ok")

    def test_live_transport_failure_surfaces_error(self):
        with tempfile.TemporaryDirectory() as d:
            with patch("keel.cli.run_argv", return_value=_proc("gh offline", ok=False)):
                rc, _, err = run(
                    [
                        "close-reconcile",
                        str(PROJECTS / "example-android.yaml"),
                        "--root",
                        d,
                        "--issue",
                        "8",
                        "--json",
                    ]
                )
        self.assertEqual(rc, 1)
        self.assertIn("gh api", err)

    def test_invalid_ledger_reports_error(self):
        with tempfile.TemporaryDirectory() as d:
            bad = Path(d) / "ledger.jsonl"
            bad.write_text("{not json", encoding="utf-8")
            rc, _, err = run(
                [
                    "close-reconcile",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    str(REPO_ROOT),
                    "--offline",
                    "--ledger-jsonl",
                    str(bad),
                    "--issue",
                    "8",
                    "--closed",
                    "--json",
                ]
            )
        self.assertEqual(rc, 1)
        self.assertIn("invalid run ledger", err)

    def test_missing_config_reports_error(self):
        rc, _, err = run(
            [
                "close-reconcile",
                "no-such.yaml",
                "--offline",
                "--issue",
                "8",
            ]
        )
        self.assertEqual(rc, 1)
        self.assertIn("no such config", err)

    def test_invalid_config_reports_error(self):
        bad = _write_raw("extends: keel\nbase_branch: main\ngates: [build]\n")
        rc, _, _ = run(
            [
                "close-reconcile",
                bad,
                "--offline",
                "--issue",
                "8",
            ]
        )
        self.assertEqual(rc, 1)

    def test_live_observation_missing_owner_repo_reports(self):
        bad = _write_raw(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
            'repo: tmp\ngates: [build]\nknobs:\n  build_gate_cmd: "true"\n'
        )
        rc, _, err = run(
            [
                "close-reconcile",
                bad,
                "--root",
                str(REPO_ROOT),
                "--issue",
                "8",
                "--json",
            ]
        )
        self.assertEqual(rc, 1)
        self.assertIn("owner and repo", err)

    def test_default_done_label_when_config_lacks_transition(self):
        # A config whose policy_pack has no status_transitions.done falls back to
        # the module default so the reconcile still has a label to check.
        raw = _write_raw(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
            'owner: o\nrepo: r\ngates: [build]\nknobs:\n  build_gate_cmd: "true"\n'
        )
        rc, out, _ = run(
            [
                "close-reconcile",
                raw,
                "--root",
                str(REPO_ROOT),
                "--offline",
                "--issue",
                "8",
                "--status-done",
                "--json",
            ]
        )
        data = json.loads(out)
        self.assertEqual(data["done_label"], "status:done")
        # status:done label present, no record → flagged.
        self.assertEqual(rc, 1)


class TestDryrunVerify(unittest.TestCase):
    def _run_offline(self, *, before, after, run_id="dry-8", issue="8", json_out=True):
        with tempfile.TemporaryDirectory() as d:
            before_path = Path(d) / "before.json"
            after_path = Path(d) / "after.json"
            before_path.write_text(json.dumps(before), encoding="utf-8")
            after_path.write_text(json.dumps(after), encoding="utf-8")
            argv = [
                "dryrun-verify",
                str(PROJECTS / "example-android.yaml"),
                "--root",
                str(REPO_ROOT),
                "--run-id",
                run_id,
                "--issue",
                issue,
                "--before-json",
                str(before_path),
                "--after-json",
                str(after_path),
            ]
            if json_out:
                argv += ["--json"]
            return run(argv)

    def test_clean_dry_run_passes(self):
        rc, out, _ = self._run_offline(
            before={"ledger_run_ids": ["r1"], "branches": ["main"], "pr_numbers": [1]},
            after={"ledger_run_ids": ["r1"], "branches": ["main"], "pr_numbers": [1]},
        )
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(data["reconcile"]["verdict"], "clean")

    def test_violated_dry_run_is_flagged(self):
        rc, out, _ = self._run_offline(
            before={"ledger_run_ids": ["r1"], "branches": ["main"], "pr_numbers": []},
            after={
                "ledger_run_ids": ["r1", "dry-8"],
                "branches": ["main", "feature/issue-8"],
                "pr_numbers": [42],
            },
        )
        data = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertEqual(data["reconcile"]["verdict"], "violated")
        kinds = sorted(f["finding"] for f in data["reconcile"]["findings"])
        self.assertEqual(kinds, ["new-branch", "new-ledger-record", "new-pr"])

    def test_human_output_clean(self):
        rc, out, _ = self._run_offline(
            before={"branches": ["main"]},
            after={"branches": ["main"]},
            json_out=False,
        )
        self.assertEqual(rc, 0)
        self.assertIn("keel dryrun-verify — clean", out)
        self.assertIn("left no new ledger record", out)

    def test_human_output_violated_lists_leaks(self):
        rc, out, _ = self._run_offline(
            before={"branches": ["main"]},
            after={"branches": ["main", "feature/issue-8"]},
            json_out=False,
        )
        self.assertEqual(rc, 1)
        self.assertIn("keel dryrun-verify — violated", out)
        self.assertIn("LEAK", out)

    def test_invalid_before_snapshot_reports_error(self):
        with tempfile.TemporaryDirectory() as d:
            before = Path(d) / "before.json"
            before.write_text("[1,2,3]", encoding="utf-8")  # not an object
            after = Path(d) / "after.json"
            after.write_text("{}", encoding="utf-8")
            rc, _, err = run(
                [
                    "dryrun-verify",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    str(REPO_ROOT),
                    "--run-id",
                    "dry-8",
                    "--issue",
                    "8",
                    "--before-json",
                    str(before),
                    "--after-json",
                    str(after),
                    "--json",
                ]
            )
        self.assertEqual(rc, 1)
        self.assertIn("invalid before snapshot", err)

    def test_invalid_after_snapshot_reports_error(self):
        with tempfile.TemporaryDirectory() as d:
            before = Path(d) / "before.json"
            before.write_text("{}", encoding="utf-8")
            after = Path(d) / "after.json"
            after.write_text("{not json", encoding="utf-8")
            rc, _, err = run(
                [
                    "dryrun-verify",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    str(REPO_ROOT),
                    "--run-id",
                    "dry-8",
                    "--issue",
                    "8",
                    "--before-json",
                    str(before),
                    "--after-json",
                    str(after),
                    "--json",
                ]
            )
        self.assertEqual(rc, 1)
        self.assertIn("invalid after snapshot", err)

    def test_missing_config_reports_error(self):
        with tempfile.TemporaryDirectory() as d:
            before = Path(d) / "before.json"
            before.write_text("{}", encoding="utf-8")
            rc, _, err = run(
                [
                    "dryrun-verify",
                    "no-such.yaml",
                    "--run-id",
                    "dry-8",
                    "--issue",
                    "8",
                    "--before-json",
                    str(before),
                ]
            )
        self.assertEqual(rc, 1)
        self.assertIn("no such config", err)

    def test_invalid_config_reports_error(self):
        bad = _write_raw("extends: keel\nbase_branch: main\ngates: [build]\n")
        with tempfile.TemporaryDirectory() as d:
            before = Path(d) / "before.json"
            before.write_text("{}", encoding="utf-8")
            rc, _, _ = run(
                [
                    "dryrun-verify",
                    bad,
                    "--run-id",
                    "dry-8",
                    "--issue",
                    "8",
                    "--before-json",
                    str(before),
                ]
            )
        self.assertEqual(rc, 1)

    def test_live_after_snapshot_flags_leaked_branch(self):
        # Live: ledger read from a fresh root (empty), branches + PRs via gh/git.
        def fake_run(argv, **kwargs):
            if argv[:2] == ["git", "for-each-ref"]:
                return _proc("main\nfeature/issue-8\n")
            if argv[:3] == ["gh", "pr", "list"]:
                return _proc(
                    json.dumps(
                        [
                            {"number": 42, "headRefName": "feature/issue-8"},
                            {"number": 7, "headRefName": "feature/issue-9"},
                        ]
                    )
                )
            return _proc("unexpected", ok=False)

        with tempfile.TemporaryDirectory() as d:
            before = Path(d) / "before.json"
            before.write_text(
                json.dumps({"branches": ["main"], "pr_numbers": []}), encoding="utf-8"
            )
            with (
                patch("keel.cli.run_argv", side_effect=fake_run),
                patch("keel.git.run_argv", side_effect=fake_run),
                patch("keel.github.run_argv", side_effect=fake_run),
            ):
                rc, out, _ = run(
                    [
                        "dryrun-verify",
                        str(PROJECTS / "example-android.yaml"),
                        "--root",
                        d,
                        "--run-id",
                        "dry-8",
                        "--issue",
                        "8",
                        "--before-json",
                        str(before),
                        "--json",
                    ]
                )
        data = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertEqual(data["reconcile"]["verdict"], "violated")
        # PR #42 (issue-8 head) flagged; PR #7 (issue-9 head) scoped out.
        prs = [f["artifact"] for f in data["reconcile"]["findings"] if f["finding"] == "new-pr"]
        self.assertEqual(prs, [42])

    def test_live_pr_transport_failure_fails_closed(self):
        # A gh failure on the AFTER snapshot must NOT report clean — an
        # unobservable PR set could hide a leaked PR. Fail closed: rc=1.
        def fake_run(argv, **kwargs):
            if argv[:2] == ["git", "for-each-ref"]:
                return _proc("main\n")
            if argv[:3] == ["gh", "pr", "list"]:
                return _proc("gh offline", ok=False)
            return _proc("unexpected", ok=False)

        with tempfile.TemporaryDirectory() as d:
            before = Path(d) / "before.json"
            before.write_text(
                json.dumps({"branches": ["main"], "pr_numbers": []}), encoding="utf-8"
            )
            with (
                patch("keel.cli.run_argv", side_effect=fake_run),
                patch("keel.git.run_argv", side_effect=fake_run),
                patch("keel.github.run_argv", side_effect=fake_run),
            ):
                rc, _, err = run(
                    [
                        "dryrun-verify",
                        str(PROJECTS / "example-android.yaml"),
                        "--root",
                        d,
                        "--run-id",
                        "dry-8",
                        "--issue",
                        "8",
                        "--before-json",
                        str(before),
                        "--json",
                    ]
                )
        self.assertEqual(rc, 1)
        self.assertIn("after snapshot incomplete", err)
        self.assertIn("gh PR listing failed", err)

    def test_live_branch_transport_failure_fails_closed(self):
        # Symmetric to the gh case: a git branch-listing failure on the AFTER
        # snapshot must fail closed, not report clean.
        def fake_run(argv, **kwargs):
            if argv[:2] == ["git", "for-each-ref"]:
                return _proc("git offline", ok=False)
            return _proc("unexpected", ok=False)

        with tempfile.TemporaryDirectory() as d:
            before = Path(d) / "before.json"
            before.write_text(
                json.dumps({"branches": ["main"], "pr_numbers": []}), encoding="utf-8"
            )
            with (
                patch("keel.cli.run_argv", side_effect=fake_run),
                patch("keel.git.run_argv", side_effect=fake_run),
                patch("keel.github.run_argv", side_effect=fake_run),
            ):
                rc, _, err = run(
                    [
                        "dryrun-verify",
                        str(PROJECTS / "example-android.yaml"),
                        "--root",
                        d,
                        "--run-id",
                        "dry-8",
                        "--issue",
                        "8",
                        "--before-json",
                        str(before),
                        "--json",
                    ]
                )
        self.assertEqual(rc, 1)
        self.assertIn("after snapshot incomplete", err)
        self.assertIn("git branch listing failed", err)

    def test_live_pr_list_skips_malformed_entries(self):
        def fake_run(argv, **kwargs):
            if argv[:2] == ["git", "for-each-ref"]:
                return _proc("main\n")
            if argv[:3] == ["gh", "pr", "list"]:
                return _proc(
                    json.dumps(
                        [
                            "nope",
                            {"number": "x", "headRefName": "feature/issue-8"},
                            {"number": 42, "headRefName": "feature/issue-8"},
                        ]
                    )
                )
            return _proc("unexpected", ok=False)

        with tempfile.TemporaryDirectory() as d:
            before = Path(d) / "before.json"
            before.write_text(
                json.dumps({"branches": ["main"], "pr_numbers": [42]}), encoding="utf-8"
            )
            with (
                patch("keel.cli.run_argv", side_effect=fake_run),
                patch("keel.git.run_argv", side_effect=fake_run),
                patch("keel.github.run_argv", side_effect=fake_run),
            ):
                rc, out, _ = run(
                    [
                        "dryrun-verify",
                        str(PROJECTS / "example-android.yaml"),
                        "--root",
                        d,
                        "--run-id",
                        "dry-8",
                        "--issue",
                        "8",
                        "--before-json",
                        str(before),
                        "--json",
                    ]
                )
        data = json.loads(out)
        # Only the well-formed PR #42 is observed, and it pre-existed → clean.
        self.assertEqual(rc, 0)
        self.assertEqual(data["reconcile"]["verdict"], "clean")


class TestVerifyBranch(unittest.TestCase):
    BASE = [
        "verify-branch",
        str(PROJECTS / "example-android.yaml"),
        "--root",
        str(REPO_ROOT),
        "--pr",
        "300",
        "--offline",
    ]

    def test_clean_offline_passes(self):
        rc, out, _ = run(
            self.BASE
            + [
                "--json",
                "--head-sha",
                "h",
                "--base-tip-sha",
                "t",
                "--merge-base-sha",
                "t",
                "--base-distance",
                "0",
                "--worktree-path",
                "/repo/worktrees/i",
                "--repo-root",
                "/repo",
                "--linked-worktree",
                "true",
            ]
        )
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(data["verification"]["status"], "pass")
        self.assertEqual(data["verification"]["verdict"], "ok")
        self.assertEqual(data["verification"]["base_branch"], "develop")

    def test_stale_base_fails(self):
        rc, out, _ = run(
            self.BASE
            + [
                "--json",
                "--head-sha",
                "h",
                "--base-tip-sha",
                "t",
                "--merge-base-sha",
                "old",
                "--base-distance",
                "9",
                "--tolerance",
                "5",
                "--linked-worktree",
                "true",
                "--worktree-path",
                "/repo/wt",
                "--repo-root",
                "/repo",
            ]
        )
        data = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertEqual(data["verification"]["verdict"], "stale")
        self.assertIn("base is stale", data["verification"]["note"])

    def test_allow_stale_base_downgrades_to_advisory_pass(self):
        rc, out, _ = run(
            self.BASE
            + [
                "--json",
                "--head-sha",
                "h",
                "--base-tip-sha",
                "t",
                "--merge-base-sha",
                "old",
                "--base-distance",
                "9",
                "--tolerance",
                "5",
                "--allow-stale-base",
                "--linked-worktree",
                "true",
                "--worktree-path",
                "/repo/wt",
                "--repo-root",
                "/repo",
            ]
        )
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(data["verification"]["status"], "pass")
        self.assertEqual(data["verification"]["verdict"], "stale")
        self.assertTrue(data["verification"]["allow_stale_base"])
        self.assertIn("advisory", data["verification"]["note"])

    def test_contaminated_primary_checkout_fails(self):
        rc, out, _ = run(
            self.BASE
            + [
                "--json",
                "--head-sha",
                "h",
                "--base-tip-sha",
                "t",
                "--merge-base-sha",
                "t",
                "--base-distance",
                "0",
                "--worktree-path",
                "/repo",
                "--repo-root",
                "/repo",
                "--linked-worktree",
                "false",
            ]
        )
        data = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertEqual(data["verification"]["verdict"], "contaminated")
        self.assertIn("primary checkout", data["verification"]["note"])

    def test_ci_no_worktree_skips_isolation(self):
        rc, out, _ = run(
            self.BASE
            + [
                "--json",
                "--head-sha",
                "h",
                "--base-tip-sha",
                "t",
                "--merge-base-sha",
                "t",
                "--base-distance",
                "0",
            ]
        )
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(data["verification"]["isolation"]["verdict"], "n/a")

    def test_human_output_renders_summary(self):
        rc, out, _ = run(
            self.BASE
            + [
                "--head-sha",
                "h",
                "--base-tip-sha",
                "t",
                "--merge-base-sha",
                "old",
                "--base-distance",
                "9",
                "--tolerance",
                "5",
                "--worktree-path",
                "/repo/wt",
                "--repo-root",
                "/repo",
                "--linked-worktree",
                "true",
            ]
        )
        self.assertEqual(rc, 1)
        self.assertIn("keel verify-branch — fail", out)
        self.assertIn("base          : refs/remotes/origin/develop", out)
        self.assertIn("verdict       : stale", out)
        self.assertIn("base-distance : 9 (tolerance 5)", out)
        self.assertIn("isolation     : ok", out)

    def test_live_path_gathers_facts_via_gh_and_git(self):
        # A non-offline run resolves the PR head via gh and the ancestry +
        # worktree facts via the git wrappers. We stub run_argv for both surfaces.
        def fake_run(argv, **kwargs):
            if argv[0] == "gh":
                body = json.dumps({"head": {"sha": SHA_HEAD, "ref": "feature/x"}})
                return _proc(body)
            if argv[:2] in (["git", "rev-parse"], ["git", "show-ref"]):
                return _proc(SHA_TIP + "\n")
            if argv[:2] == ["git", "merge-base"]:
                return _proc(SHA_TIP + "\n")
            if argv[:2] == ["git", "rev-list"]:
                return _proc("0\n")
            if argv[:3] == ["git", "worktree", "list"]:
                porcelain = (
                    "worktree /repo\nHEAD aaa\nbranch refs/heads/develop\n\n"
                    "worktree /repo/worktrees/i\nHEAD bbb\nbranch refs/heads/feature/x\n"
                )
                return _proc(porcelain)
            raise AssertionError(f"unexpected argv {argv}")

        with (
            patch("keel.cli.run_argv", side_effect=fake_run),
            patch("keel.git.run_argv", side_effect=fake_run),
        ):
            rc, out, _ = run(
                [
                    "verify-branch",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    "/repo",
                    "--pr",
                    "300",
                    "--json",
                ]
            )
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(data["head_ref"], "feature/x")
        self.assertEqual(data["verification"]["verdict"], "ok")
        self.assertTrue(data["verification"]["isolation"]["is_linked_worktree"])

    def test_live_worktree_list_failure_skips_isolation(self):
        def fake_run(argv, **kwargs):
            if argv[0] == "gh":
                body = json.dumps({"head": {"sha": SHA_HEAD, "ref": "feature/x"}})
                return _proc(body)
            if argv[:2] in (["git", "rev-parse"], ["git", "show-ref"]):
                return _proc(SHA_TIP + "\n")
            if argv[:2] == ["git", "merge-base"]:
                return _proc(SHA_TIP + "\n")
            if argv[:2] == ["git", "rev-list"]:
                return _proc("0\n")
            if argv[:3] == ["git", "worktree", "list"]:
                return _proc("", ok=False)
            raise AssertionError(f"unexpected argv {argv}")

        with (
            patch("keel.cli.run_argv", side_effect=fake_run),
            patch("keel.git.run_argv", side_effect=fake_run),
        ):
            rc, out, _ = run(
                [
                    "verify-branch",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    "/repo",
                    "--pr",
                    "300",
                    "--json",
                ]
            )
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(data["verification"]["isolation"]["verdict"], "n/a")

    def test_live_branch_not_checked_out_skips_isolation(self):
        def fake_run(argv, **kwargs):
            if argv[0] == "gh":
                body = json.dumps({"head": {"sha": SHA_HEAD, "ref": "feature/absent"}})
                return _proc(body)
            if argv[:2] in (["git", "rev-parse"], ["git", "show-ref"]):
                return _proc(SHA_TIP + "\n")
            if argv[:2] == ["git", "merge-base"]:
                return _proc(SHA_TIP + "\n")
            if argv[:2] == ["git", "rev-list"]:
                return _proc("0\n")
            if argv[:3] == ["git", "worktree", "list"]:
                return _proc("worktree /repo\n")
            raise AssertionError(f"unexpected argv {argv}")

        with (
            patch("keel.cli.run_argv", side_effect=fake_run),
            patch("keel.git.run_argv", side_effect=fake_run),
        ):
            rc, out, _ = run(
                [
                    "verify-branch",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    "/repo",
                    "--pr",
                    "300",
                    "--json",
                ]
            )
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(data["verification"]["isolation"]["verdict"], "n/a")

    def test_live_head_without_ref_skips_isolation(self):
        # gh returns a head SHA but no ref → no branch to locate locally.
        def fake_run(argv, **kwargs):
            if argv[0] == "gh":
                return _proc(json.dumps({"head": {"sha": SHA_HEAD}}))
            if argv[:2] in (["git", "rev-parse"], ["git", "show-ref"]):
                return _proc(SHA_TIP + "\n")
            if argv[:2] == ["git", "merge-base"]:
                return _proc(SHA_TIP + "\n")
            if argv[:2] == ["git", "rev-list"]:
                return _proc("0\n")
            raise AssertionError(f"unexpected argv {argv}")

        with (
            patch("keel.cli.run_argv", side_effect=fake_run),
            patch("keel.git.run_argv", side_effect=fake_run),
        ):
            rc, out, _ = run(
                [
                    "verify-branch",
                    str(PROJECTS / "example-android.yaml"),
                    "--root",
                    "/repo",
                    "--pr",
                    "300",
                    "--json",
                ]
            )
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(data["verification"]["isolation"]["verdict"], "n/a")
        self.assertEqual(data["verification"]["ancestry"]["verdict"], "ok")

    def test_live_missing_owner_repo_reports_cleanly(self):
        bad = _write_raw(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
            'repo: tmp\ngates: [build]\nknobs:\n  build_gate_cmd: "true"\n'
        )
        rc, _, err = run(
            [
                "verify-branch",
                bad,
                "--root",
                str(REPO_ROOT),
                "--pr",
                "300",
                "--json",
            ]
        )
        self.assertEqual(rc, 1)
        self.assertIn("owner and repo", err)

    def test_missing_config_reports_error(self):
        rc, _, err = run(
            [
                "verify-branch",
                "no-such.yaml",
                "--pr",
                "300",
                "--offline",
            ]
        )
        self.assertEqual(rc, 1)
        self.assertIn("no such config", err)

    def test_invalid_config_reports_error(self):
        bad = _write_raw("extends: keel\nbase_branch: main\ngates: [build]\n")
        rc, _, _ = run(
            [
                "verify-branch",
                bad,
                "--pr",
                "300",
                "--offline",
            ]
        )
        self.assertEqual(rc, 1)

    def test_negative_tolerance_rejected(self):
        with self.assertRaisesRegex(cli.argparse.ArgumentTypeError, "non-negative"):
            cli._nonnegative_int("-1")
        self.assertEqual(cli._nonnegative_int("0"), 0)

    def test_human_output_fully_clean_has_no_note(self):
        # All facts resolved + ok → no note line printed (the no-note branch).
        rc, out, _ = run(
            self.BASE
            + [
                "--head-sha",
                "h",
                "--base-tip-sha",
                "t",
                "--merge-base-sha",
                "t",
                "--base-distance",
                "0",
                "--worktree-path",
                "/repo/wt",
                "--repo-root",
                "/repo",
                "--linked-worktree",
                "true",
            ]
        )
        self.assertEqual(rc, 0)
        self.assertIn("keel verify-branch — pass", out)
        self.assertIn("base-distance : 0 (tolerance 5)", out)
        self.assertNotIn("note", out)

    def test_human_output_omits_distance_when_base_unresolved(self):
        # No base facts → base_distance is None, so no distance line is printed.
        rc, out, _ = run(self.BASE + ["--head-sha", "h"])
        self.assertEqual(rc, 0)
        self.assertNotIn("base-distance", out)
        self.assertIn("isolation     : n/a", out)


class TestVerifyBranchFactGathering(unittest.TestCase):
    """Direct unit coverage for the live fact-gathering seam branches."""

    def _args(self, **kw):
        base = dict(
            path=str(PROJECTS / "example-android.yaml"),
            root="/repo",
            pr=300,
            offline=False,
            head_sha=None,
            head_ref=None,
            base_tip_sha=None,
            merge_base_sha=None,
            base_distance=None,
            worktree_path=None,
            repo_root=None,
            linked_worktree=None,
        )
        base.update(kw)
        return Namespace(**base)

    def test_an_unresolvable_remote_base_skips_rather_than_using_the_local_branch(self):
        """verify-branch asks about `origin/<base>` or declines (#1184 round 2).

        `_ship_base_ref` falls back to the local branch so a *diff* always has something
        to diff against. That fallback is wrong here: the ancestry verdict would be
        answered against a ref that may be days behind, while the summary still prints
        `origin/<base>` — a pass reported for an origin nobody observed.
        `docs/keel/cli.md` and `branchscope._check_ancestry` both promise the skip.
        """
        asked: list[str] = []

        def _resolve_ref(ref, **kwargs):
            asked.append(ref)
            # The shape that matters: the remote ref is gone, the local branch is not.
            return None if ref.startswith("refs/remotes/origin/") else "local1234"

        with (
            patch("keel.git.resolve_ref", side_effect=_resolve_ref),
            patch("keel.git.rev_parse", side_effect=AssertionError("rev-parse is not exact")),
            patch("keel.git.merge_base", return_value=None),
            patch("keel.git.rev_count", return_value=None),
            patch("keel.cli._gh_json", return_value={"head": {"sha": "h", "ref": "r"}}),
        ):
            # Worktree facts supplied so only the ancestry seam is exercised here.
            facts = cli._gather_branch_facts(
                self._args(worktree_path="/repo", repo_root="/repo", linked_worktree=False),
                "develop",
            )

        self.assertIsNone(facts["base_tip_sha"], "a missing origin ref must skip, not substitute")
        self.assertEqual(
            asked, ["refs/remotes/origin/develop"], "the local branch must not be asked for"
        )

    def test_supplied_facts_short_circuit_live_calls(self):
        # Ancestry facts pre-supplied + no head_ref → every `is None` guard takes
        # its False side and the worktree lookup is skipped, so no git/gh call runs.
        def boom(*a, **k):
            raise AssertionError("no live call expected")

        args = self._args(
            head_sha="h",
            base_tip_sha="t",
            merge_base_sha="t",
            base_distance=0,
            worktree_path="/repo/wt",
            repo_root="/repo",
            linked_worktree="true",
        )
        with (
            patch("keel.cli._gh_json", side_effect=boom),
            patch("keel.git.run_argv", side_effect=boom),
        ):
            facts = cli._gather_branch_facts(args, "develop")
        self.assertEqual(facts["head_sha"], "h")
        self.assertEqual(facts["base_distance"], 0)
        self.assertTrue(facts["is_linked_worktree"])

    def test_head_without_ref_skips_local_worktree_lookup(self):
        # head_ref stays None → the `head_ref is not None` guard is False and the
        # worktree lookup is skipped without calling git for it.
        def fake_run(argv, **kwargs):
            if argv[:2] in (["git", "rev-parse"], ["git", "show-ref"]):
                return _proc(SHA_TIP + "\n")
            raise AssertionError(f"unexpected {argv}")

        args = self._args(head_sha=SHA_HEAD, merge_base_sha=SHA_TIP, base_distance=0)
        with patch("keel.git.run_argv", side_effect=fake_run):
            facts = cli._gather_branch_facts(args, "develop")
        self.assertIsNone(facts["is_linked_worktree"])
        self.assertEqual(facts["base_tip_sha"], SHA_TIP)

    def test_local_facts_do_not_override_supplied_worktree_path(self):
        # worktree_path/is_linked supplied as flags; a live worktree lookup still
        # runs (head_ref set) but the supplied values win the `or`/`is None` guards.
        def fake_run(argv, **kwargs):
            if argv[:3] == ["git", "worktree", "list"]:
                porcelain = (
                    "worktree /repo\nbranch refs/heads/develop\n\n"
                    "worktree /repo/wt-auto\nbranch refs/heads/feature/x\n"
                )
                return _proc(porcelain)
            raise AssertionError(f"unexpected {argv}")

        args = self._args(
            head_sha="h",
            head_ref="feature/x",
            base_tip_sha="t",
            merge_base_sha="t",
            base_distance=0,
            worktree_path="/supplied/wt",
            repo_root="/supplied",
            linked_worktree="false",
        )
        with patch("keel.git.run_argv", side_effect=fake_run):
            facts = cli._gather_branch_facts(args, "develop")
        self.assertEqual(facts["worktree_path"], "/supplied/wt")
        self.assertEqual(facts["repo_root"], "/supplied")
        self.assertFalse(facts["is_linked_worktree"])

    def test_empty_porcelain_returns_none(self):
        self.assertEqual(cli._parse_worktree_porcelain(""), [])
        with patch("keel.git.run_argv", side_effect=lambda *a, **k: _proc("\n")):
            self.assertIsNone(cli._local_worktree_facts("feature/x", cwd="/repo"))


class TestStepVerifyAndRunControls(unittest.TestCase):
    def test_step_verify_passes_with_handoff_and_evidence(self):
        handoff = stepverifier.build_handoff(
            step_id="s7",
            evidence_ids=["review-verdict-1"],
        )
        evidence_report = {
            "results": [{"id": "review-verdict-1", "ok": True}],
        }
        rc, out, _ = run(
            [
                "step-verify",
                "--step",
                "s7",
                "--handoff-file",
                _write_raw(json.dumps(handoff)),
                "--evidence-report",
                _write_raw(json.dumps(evidence_report)),
                "--reviewers",
                "1",
                "--json",
            ]
        )

        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["verification"]["status"], "pass")
        self.assertEqual(data["verification"]["required_evidence"], ["review-verdict-1"])

    def test_step_verify_human_pass_without_missing(self):
        handoff = stepverifier.build_handoff(step_id="s4")
        evidence_report = {"results": []}
        rc, out, _ = run(
            [
                "step-verify",
                "--step",
                "s4",
                "--handoff-file",
                _write_raw(json.dumps(handoff)),
                "--evidence-report",
                _write_raw(json.dumps(evidence_report)),
            ]
        )

        self.assertEqual(rc, 0)
        self.assertIn("keel step-verify", out)
        self.assertIn("required      : 0", out)

    def test_step_verify_fails_closed_for_bad_handoff_and_bad_json_shape(self):
        rc_bad, out_bad, _ = run(
            [
                "step-verify",
                "--step",
                "s7",
                "--handoff-file",
                _write_raw(json.dumps({"step_id": "s7"})),
                "--evidence-report",
                _write_raw(json.dumps({"results": []})),
                "--reviewers",
                "1",
                "--json",
            ]
        )
        rc_shape, _, err_shape = run(
            [
                "step-verify",
                "--step",
                "s7",
                "--handoff-file",
                _write_raw("[]"),
                "--evidence-report",
                _write_raw(json.dumps({"results": []})),
                "--reviewers",
                "1",
            ]
        )

        self.assertEqual(rc_bad, 1)
        self.assertEqual(json.loads(out_bad)["verification"]["status"], "fail")
        self.assertEqual(rc_shape, 1)
        self.assertIn("must contain a JSON object", err_shape)

    def test_runcontrols_appends_event_and_halts_on_cap(self):
        with tempfile.TemporaryDirectory() as d:
            events = Path(d) / "events.json"
            rc_first, out_first, _ = run(
                [
                    "runcontrols",
                    str(events),
                    "--slot",
                    "fixloop",
                    "--action",
                    "fix",
                    "--json",
                ]
            )
            rc_halt, out_halt, _ = run(
                [
                    "runcontrols",
                    str(events),
                    "--slot",
                    "fixloop",
                    "--action",
                    "fix",
                    "--step-cap",
                    "fixloop=1",
                    "--json",
                ]
            )

            stored = json.loads(events.read_text(encoding="utf-8"))

        self.assertEqual(rc_first, 0)
        self.assertEqual(json.loads(out_first)["run_controls"]["status"], "pass")
        self.assertEqual(rc_halt, 1)
        self.assertEqual(json.loads(out_halt)["run_controls"]["status"], "halt")
        self.assertEqual(len(stored), 2)

    def test_runcontrols_dry_run_and_invalid_step_cap(self):
        with tempfile.TemporaryDirectory() as d:
            events = Path(d) / "events.json"
            rc_dry, out_dry, _ = run(
                [
                    "runcontrols",
                    str(events),
                    "--slot",
                    "tester",
                    "--dry-run",
                    "--json",
                ]
            )
            rc_bad, _, err_bad = run(
                [
                    "runcontrols",
                    str(events),
                    "--step-cap",
                    "bad",
                ]
            )

            exists = events.exists()

        self.assertEqual(rc_dry, 0)
        self.assertFalse(json.loads(out_dry)["appended"])
        self.assertFalse(exists)
        self.assertEqual(rc_bad, 1)
        self.assertIn("--step-cap must use SLOT=N", err_bad)

    def test_runcontrols_human_halt_event_json_and_step_cap_errors(self):
        with tempfile.TemporaryDirectory() as d:
            events = Path(d) / "events.json"
            event = Path(d) / "event.json"
            events.write_text(
                json.dumps(
                    [
                        {"slot": "fixloop", "action": "fix"},
                    ]
                ),
                encoding="utf-8",
            )
            event.write_text(json.dumps({"slot": "fixloop", "action": "fix"}), encoding="utf-8")
            rc_human, out_human, _ = run(
                [
                    "runcontrols",
                    str(events),
                    "--event-json",
                    str(event),
                    "--step-cap",
                    "fixloop=1",
                ]
            )
            rc_bad_int, _, err_bad_int = run(
                [
                    "runcontrols",
                    str(events),
                    "--step-cap",
                    "fixloop=nope",
                ]
            )
            rc_bad_empty, _, err_bad_empty = run(
                [
                    "runcontrols",
                    str(events),
                    "--step-cap",
                    "=0",
                ]
            )

        self.assertEqual(rc_human, 1)
        self.assertIn("halt", out_human)
        self.assertEqual(rc_bad_int, 1)
        self.assertIn("positive integer", err_bad_int)
        self.assertEqual(rc_bad_empty, 1)
        self.assertIn("N > 0", err_bad_empty)

    def test_runcontrols_records_soft_failure_event(self):
        with tempfile.TemporaryDirectory() as d:
            events = Path(d) / "events.json"
            rc, out, _ = run(
                [
                    "runcontrols",
                    str(events),
                    "--slot",
                    "tester",
                    "--soft-failure",
                    "--json",
                ]
            )

        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(out)["event"]["soft_failure"])

    def test_runcontrols_human_pass_without_event(self):
        with tempfile.TemporaryDirectory() as d:
            events = Path(d) / "events.json"
            events.write_text("[]", encoding="utf-8")
            rc, out, _ = run(["runcontrols", str(events)])

        self.assertEqual(rc, 0)
        self.assertIn("keel runcontrols", out)
        self.assertIn("events        : 0", out)

    def test_ship_ledger_stamps_run_controls_and_blocks_on_halt(self):
        with tempfile.TemporaryDirectory() as d:
            events = Path(d) / "events.json"
            events.write_text(
                json.dumps(
                    [
                        {"slot": "fixloop", "action": "fix"},
                        {"slot": "fixloop", "action": "fix"},
                    ]
                ),
                encoding="utf-8",
            )
            rc, out, _ = run(
                [
                    "ship",
                    _write_config("'true'"),
                    "--root",
                    d,
                    "--run-events-file",
                    str(events),
                    "--max-rounds",
                    "1",
                    "--json",
                ]
            )

        self.assertEqual(rc, 1)
        record = json.loads(out)["result"]["run_ledger"]["record"]
        self.assertEqual(record["run_controls"]["status"], "halt")
        self.assertEqual(record["run_controls"]["summary"]["event_count"], 2)

    def test_ship_invalid_run_events_file_and_human_halt(self):
        with tempfile.TemporaryDirectory() as d:
            events = Path(d) / "events.json"
            events.write_text("{}", encoding="utf-8")
            rc_bad, _, err_bad = run(
                [
                    "ship",
                    _write_config("'true'"),
                    "--root",
                    d,
                    "--run-events-file",
                    str(events),
                ]
            )
            events.write_text(
                json.dumps(
                    [
                        {"slot": "fixloop", "action": "fix"},
                        {"slot": "fixloop", "action": "fix"},
                    ]
                ),
                encoding="utf-8",
            )
            rc_halt, out_halt, err_halt = run(
                [
                    "ship",
                    _write_config("'true'"),
                    "--root",
                    d,
                    "--run-events-file",
                    str(events),
                    "--max-rounds",
                    "1",
                ]
            )

        self.assertEqual(rc_bad, 1)
        self.assertIn("must contain a JSON array", err_bad)
        self.assertEqual(rc_halt, 1)
        self.assertIn("run controls  : halt", out_halt)
        self.assertIn("run controls halted:", err_halt)

    def test_step_verify_human_missing_and_unknown_step(self):
        handoff = stepverifier.build_handoff(step_id="s7")
        evidence_report = {"results": []}
        rc_missing, out_missing, _ = run(
            [
                "step-verify",
                "--step",
                "s7",
                "--handoff-file",
                _write_raw(json.dumps(handoff)),
                "--evidence-report",
                _write_raw(json.dumps(evidence_report)),
                "--reviewers",
                "1",
            ]
        )
        rc_unknown, _, err_unknown = run(
            [
                "step-verify",
                "--step",
                "s404",
                "--handoff-file",
                _write_raw(json.dumps(handoff)),
                "--evidence-report",
                _write_raw(json.dumps(evidence_report)),
            ]
        )

        self.assertEqual(rc_missing, 1)
        self.assertIn("missing", out_missing)
        self.assertIn("required      : 1", out_missing)
        self.assertEqual(rc_unknown, 1)
        self.assertIn("unknown backbone step", err_unknown)


class TestRollupReadsTheWholeUnion(unittest.TestCase):
    """`statusCheckRollup` is a union, and the reducer used to read half of it (#1202).

    A `CheckRun` carries `status` + `conclusion`. A `StatusContext` — a commit status,
    which is how non-Actions CI and most third-party integrations report — carries its
    whole verdict in `state`. Reading only the first pair meant a status arrived with no
    conclusion and no recognised pending status: neither failing nor in flight, and
    therefore counted as a check that had **reported**. A failing Jenkins status scored
    the head `pass` and did not block `keel merge`.

    Latent on this repository and live for a consumer: `main` at `d432725` carries 29
    check-runs and **zero** commit statuses, and every rollup entry on PR #1183 is a
    `CheckRun`.

    One fixture, asked of the reducer directly, because both transports now hand it the
    same shape — #1175 had translated on the REST side only, which is how the wire that
    nearly every run takes kept the gap.
    """

    def _check_run(self, conclusion, status="COMPLETED"):
        return {"name": "ci", "status": status, "conclusion": conclusion}

    def _status(self, state, context="jenkins"):
        return {"context": context, "state": state}

    def test_a_failing_commit_status_fails_the_rollup(self):
        for state in ("FAILURE", "ERROR"):
            with self.subTest(state=state):
                verdict = cli._ci_rollup_state([self._status(state)])
                self.assertEqual(verdict["state"], "fail")
                self.assertEqual(verdict["reason"], state)

    def test_a_pending_commit_status_is_pending_not_reported(self):
        for state in ("PENDING", "EXPECTED"):
            with self.subTest(state=state):
                self.assertEqual(cli._ci_rollup_state([self._status(state)])["state"], "pending")

    def test_a_passing_commit_status_passes(self):
        self.assertEqual(cli._ci_rollup_state([self._status("SUCCESS")])["state"], "pass")

    def test_a_failing_status_beside_a_green_check_run_still_fails(self):
        # The case that matters: Actions is green, the other CI is not, and the merge
        # gate reads one verdict for the head.
        verdict = cli._ci_rollup_state([self._check_run("SUCCESS"), self._status("FAILURE")])
        self.assertEqual(verdict["state"], "fail")

    def test_a_rollup_of_check_runs_alone_is_unchanged(self):
        # This repository's own merges: nothing here may move.
        self.assertEqual(cli._ci_rollup_state([self._check_run("SUCCESS")])["state"], "pass")
        self.assertEqual(cli._ci_rollup_state([self._check_run("FAILURE")])["state"], "fail")
        self.assertEqual(
            cli._ci_rollup_state([self._check_run(None, "IN_PROGRESS")])["state"], "pending"
        )
        self.assertEqual(cli._ci_rollup_state([])["state"], "no-checks")

    def test_a_check_run_is_not_re_judged_by_a_field_it_does_not_own(self):
        # `state` is read only when neither `conclusion` nor `status` is there. A
        # CheckRun that happened to carry one must keep answering from its own fields.
        entry = {**self._check_run("SUCCESS"), "state": "FAILURE"}
        self.assertEqual(cli._ci_rollup_state([entry])["state"], "pass")

    def test_a_pending_status_outranks_a_concluded_one_for_the_same_context(self):
        # The dedupe keeps the most recent entry per identity, and "in flight" is more
        # recent than "concluded" — a rerun cannot be queued before the last one ended.
        rollup = [self._status("FAILURE"), self._status("PENDING")]
        self.assertEqual(cli._ci_rollup_state(rollup)["state"], "pending")


class _GraphqlBlockedGh:
    """A `gh` that serves the REST API and refuses GraphQL, as a proxy does (#1175).

    This is the host `keel merge` could not run on: `gh pr view --json` and
    `gh pr merge` both go over GraphQL, so every one of them failed before the claim,
    the window re-check, the rollup read or the evidence verification had run — and
    #1169, #1170 and #1171 were squash-merged by hand for that reason.

    Recording every argv is the point: the assertions below are about *which wire*
    each question went over, and a stub that answered without remembering could not
    tell a REST run from a GraphQL one that happened to return the same values.
    """

    def __init__(
        self,
        *,
        rest: dict[str, str] | None = None,
        merge_ok: bool = True,
        landed: str = "behind",
    ):
        self.calls: list[list[str]] = []
        self._rest = rest or {}
        self._merge_ok = merge_ok
        #: What `compare/<base>...<sha>` reports. `behind` is the post-merge truth: the
        #: merge commit is reachable from the base branch. `diverged` is the speculative
        #: test merge REST serves in `merge_commit_sha` while a PR is still open.
        self._landed = landed

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        if argv[:2] == ["gh", "pr"] or argv[:3] == ["gh", "api", "graphql"]:
            return CommandResult(False, 1, "HTTP 403: GraphQL is blocked by this proxy")
        if argv[:2] != ["gh", "api"]:
            return CommandResult(False, 1, f"unexpected argv: {argv}")
        if any("/compare/" in part for part in argv):
            return _proc(self._landed)
        if "-X" in argv and "PUT" in argv:
            return (
                _proc(json.dumps({"merged": True, "sha": "m1"}))
                if self._merge_ok
                else CommandResult(False, 1, "422 Head branch was modified")
            )
        for fragment, body in self._rest.items():
            if any(fragment in part for part in argv):
                return _proc(body)
        return _proc("[]")

    def argv_for(self, fragment: str) -> list[str] | None:
        for argv in self.calls:
            if any(fragment in part for part in argv):
                return argv
        return None


class TestVerifyMergeOverRest(unittest.TestCase):
    """The post-merge drift check on the same host (#1175).

    It never ran there at all: `pr_merge_window` and `pr_files` are `gh pr view --json`,
    so the report came back `unknown` and exited 2 — "could not look" — for every merge
    on a proxy-restricted runner.
    """

    #: Merged at 10:00, branched at 09:00. #550 merged inside that window and touched
    #: the same file, which is the shape a stale-base squash reverts.
    _PULL_543 = json.dumps(
        {
            "created_at": "2026-06-01T09:00:00Z",
            "merged_at": "2026-06-01T10:00:00Z",
            "base": {"ref": "main"},
            "merge_commit_sha": "deadbeef",
        }
    )
    _CLOSED = json.dumps(
        [
            {
                "number": 550,
                "merged_at": "2026-06-01T09:30:00Z",
                "updated_at": "2026-06-01T09:30:00Z",
            },
            {
                "number": 543,
                "merged_at": "2026-06-01T10:00:00Z",
                "updated_at": "2026-06-01T10:00:00Z",
            },
        ]
    )

    def _verify(self, gh, *, argv_extra=()):
        with patch("keel.github.run_argv", gh), patch("keel.github.run_argv_retry", gh):
            return run(
                [
                    "verify-merge",
                    str(PROJECTS / "keel.yaml"),
                    "--root",
                    str(REPO_ROOT),
                    "--pr",
                    "543",
                    "--json",
                    *argv_extra,
                ]
            )

    def test_drift_is_found_over_rest(self):
        gh = _GraphqlBlockedGh(
            rest={
                "/pulls/543/files": "a.py",
                "/pulls/550/files": "a.py",
                "/pulls/543": self._PULL_543,
                "/commits/deadbeef": "a.py",
                "state=closed": self._CLOSED,
            }
        )
        rc, out, _ = self._verify(gh)
        payload = json.loads(out)
        self.assertEqual(rc, 1, payload)
        self.assertEqual(payload["status"], "drift")
        self.assertEqual(payload["overtaken"], {"a.py": 550})
        self.assertEqual(payload["transport"], cli.TRANSPORT_REST)

    def test_a_speculative_test_merge_sha_is_not_verified_as_the_merge(self):
        # REST fills `merge_commit_sha` with the test-merge SHA while a pull request is
        # open, and serves it briefly after. Judged as the merge, the drift check reads
        # `refs/pull/N/merge` instead of the squash that landed.
        gh = _GraphqlBlockedGh(
            rest={
                "/pulls/543/files": "a.py",
                "/pulls/543": self._PULL_543,
                "/commits/deadbeef": "a.py",
                "state=closed": self._CLOSED,
            },
            landed="diverged",
        )
        rc, out, _ = self._verify(gh)
        payload = json.loads(out)
        self.assertEqual(rc, 2, payload)
        self.assertEqual(payload["status"], "unknown")

    def test_the_absence_of_drift_is_reported_over_rest_too(self):
        # "Reports drift or its absence" is the acceptance, and `unknown` is neither.
        gh = _GraphqlBlockedGh(
            rest={
                "/pulls/543/files": "a.py",
                "/pulls/550/files": "b.py",
                "/pulls/543": self._PULL_543,
                "/commits/deadbeef": "a.py",
                "state=closed": self._CLOSED,
            }
        )
        rc, out, _ = self._verify(gh)
        payload = json.loads(out)
        self.assertEqual(rc, 0, payload)
        self.assertEqual(payload["status"], "clean")
        self.assertEqual(payload["transport"], cli.TRANSPORT_REST)


class TestMergeOverRest(unittest.TestCase):
    """`keel merge` on a host whose proxy serves REST and blocks GraphQL (#1175).

    Only the transport changes. The claim, the window re-check, the CI rollup, the
    evidence contract, the SHA-pinned gates-pass and `MERGED` as the authoritative
    outcome are the same objects, asked over a different wire.
    """

    _PULL = json.dumps({"head": {"sha": "abc"}, "mergeable_state": "clean", "merge_commit_sha": ""})
    _CHECKS = json.dumps(
        {"check_runs": [{"name": "ci", "status": "completed", "conclusion": "success"}]}
    )
    #: The same pull request once it has merged, for the post-merge drift read.
    _PULL_MERGED = json.dumps(
        {
            "head": {"sha": "abc"},
            "mergeable_state": "clean",
            "created_at": "2026-06-01T09:00:00Z",
            "merged_at": "2026-06-01T10:00:00Z",
            "base": {"ref": "main"},
            "merge_commit_sha": "deadbeef",
        }
    )

    def _merge(self, gh, *, argv_extra=(), json_out=True):
        with (
            patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
            patch("keel.cli.window.is_merge_open", return_value=True),
            patch("keel.github.run_argv", gh),
            patch("keel.github.run_argv_retry", gh),
            patch(
                "keel.cli._verify_merge_evidence",
                return_value={
                    "head_sha": "abc",
                    "enforced": True,
                    "verification": {"status": "pass", "missing": []},
                },
            ),
            patch("keel.cli.ledger.read_records", return_value=[]),
            patch("keel.cli.ledger.gates_pass_for_head", return_value=(True, {"run_id": "RUN-1"})),
            patch("keel.cli._merge_drift_report", return_value={"status": "clean"}),
        ):
            return run([*_merge_args(json_out=json_out), *argv_extra])

    def test_a_blocked_graphql_endpoint_still_completes_the_full_s10_path(self):
        gh = _GraphqlBlockedGh(
            rest={"/pulls/123": self._PULL, "/check-runs": self._CHECKS, "/statuses": "[]"}
        )
        rc, out, _ = self._merge(gh)
        payload = json.loads(out)
        self.assertEqual(rc, 0, payload)
        self.assertTrue(payload["merged"])
        self.assertEqual(payload["transport"], cli.TRANSPORT_REST)
        # Everything the contract reads was still read: the state machine, the rollup
        # and the head the gates-pass is pinned to.
        self.assertEqual(payload["ci"]["state"], "pass")
        self.assertEqual(payload["gates_sha"]["head_sha"], "abc")
        # And the GraphQL read was tried first, then the probe settled it — a host that
        # can reach GraphQL must not pay for this path.
        self.assertIsNotNone(gh.argv_for("--json"))
        self.assertIsNotNone(gh.argv_for("query=query{__typename}"))

    def test_the_rest_merge_is_pinned_to_the_head_it_verified(self):
        gh = _GraphqlBlockedGh(
            rest={"/pulls/123": self._PULL, "/check-runs": self._CHECKS, "/statuses": "[]"}
        )
        self._merge(gh)
        argv = gh.argv_for("/merge")
        self.assertIsNotNone(argv)
        # REST takes `sha` as its own head pin, so the merge is refused server-side if
        # the branch moved between the snapshot and the call. The GraphQL merge sends the
        # same pin as `--match-head-commit` (`test_the_graphql_merge_is_pinned_…`).
        self.assertIn("sha=abc", argv)
        self.assertIn("merge_method=squash", argv)

    def test_a_rest_merge_that_fails_is_reported_not_retried_over_graphql(self):
        gh = _GraphqlBlockedGh(
            rest={"/pulls/123": self._PULL, "/check-runs": self._CHECKS, "/statuses": "[]"},
            merge_ok=False,
        )
        rc, out, _ = self._merge(gh)
        payload = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertFalse(payload["merged"])
        # One merge attempt. A merge that failed for an unknown reason may or may not
        # have landed, and re-driving it over a second wire is how one pull request
        # gets merged twice — which is why the transport is fixed before any write.
        self.assertEqual(sum(1 for argv in gh.calls if "PUT" in argv), 1)

    def test_transport_rest_forces_the_wire_without_probing(self):
        gh = _GraphqlBlockedGh(
            rest={"/pulls/123": self._PULL, "/check-runs": self._CHECKS, "/statuses": "[]"}
        )
        rc, out, _ = self._merge(gh, argv_extra=("--transport", "rest"))
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.loads(out)["transport"], cli.TRANSPORT_REST)
        # Nothing was asked over GraphQL at all — not the read, and not the probe.
        self.assertIsNone(gh.argv_for("--json"))
        self.assertIsNone(gh.argv_for("query=query{__typename}"))

    def test_a_pull_request_rest_cannot_return_is_a_refusal(self):
        # An unreadable snapshot refuses the merge; it does not merge on defaults.
        gh = _GraphqlBlockedGh(rest={"/pulls/123": "[]"})
        rc, out, _ = self._merge(gh, argv_extra=("--transport", "rest"))
        payload = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertIn("unable to read PR merge snapshot", payload["reason"])
        self.assertEqual(payload["transport"], cli.TRANSPORT_REST)

    def test_a_pull_request_with_no_head_sha_reads_as_no_checks(self):
        # No head means nothing to ask the check endpoints about, so the rollup stays
        # empty — which is `no-checks`, and refuses on a non-docs PR rather than passing.
        gh = _GraphqlBlockedGh(
            rest={"/pulls/123": json.dumps({"head": {}, "mergeable_state": "clean"})}
        )
        rc, out, _ = self._merge(gh, argv_extra=("--transport", "rest"))
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(out)["ci"]["state"], "no-checks")
        # The check endpoints were never asked: there was no commit to ask about.
        self.assertIsNone(gh.argv_for("/check-runs"))

    def test_the_drift_check_after_the_merge_keeps_the_transport_already_chosen(self):
        """s10's own drift check must not re-probe for a decision already made.

        `keel merge` runs `verify-merge`'s report itself once the merge lands. Letting it
        resolve the transport again would ask the endpoint a second time on every merge,
        and could answer differently from the read the merge was actually performed over.
        """
        gh = _GraphqlBlockedGh(
            rest={
                "/pulls/123/files": "a.py",
                "/pulls/123": self._PULL_MERGED,
                "/check-runs": self._CHECKS,
                "/statuses": "[]",
                "/commits/deadbeef": "a.py",
                "state=closed": "[]",
            }
        )
        with (
            patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
            patch("keel.cli.window.is_merge_open", return_value=True),
            patch("keel.github.run_argv", gh),
            patch("keel.github.run_argv_retry", gh),
            patch(
                "keel.cli._verify_merge_evidence",
                return_value={
                    "head_sha": "abc",
                    "enforced": True,
                    "verification": {"status": "pass", "missing": []},
                },
            ),
            patch("keel.cli.ledger.read_records", return_value=[]),
            patch("keel.cli.ledger.gates_pass_for_head", return_value=(True, {"run_id": "RUN-1"})),
        ):
            rc, out, _ = run([*_merge_args(json_out=True), "--transport", "rest"])
        payload = json.loads(out)
        self.assertEqual(rc, 0, payload)
        self.assertEqual(payload["merge_verification"]["transport"], cli.TRANSPORT_REST)
        # Forced, so the probe never ran at all — before or after the merge.
        self.assertIsNone(gh.argv_for("query=query{__typename}"))

    def test_the_human_output_names_the_fallback_but_not_the_ordinary_wire(self):
        # A run that went over GraphQL went the way every run goes; a run that fell back
        # did so because this host cannot reach an endpoint, and that is worth seeing
        # without asking for `--json`.
        gh = _GraphqlBlockedGh(
            rest={"/pulls/123": self._PULL, "/check-runs": self._CHECKS, "/statuses": "[]"}
        )
        _, out, _ = self._merge(gh, json_out=False)
        self.assertIn("transport: gh-rest", out)
        self.assertIn("GraphQL is unreachable", out)

    def test_an_unreadable_rollup_refuses_rather_than_reading_as_empty(self):
        """ "No check has reported" and "I could not ask" are different answers.

        An empty rollup is `no-checks`, which the docs-only carve-out is allowed to merge
        through. Collapsing an unreadable one into it would let an unreachable endpoint
        stand in for a green head on any docs pull request.
        """

        class _NoChecks(_GraphqlBlockedGh):
            def __call__(self, argv, **kwargs):
                if any("/check-runs" in part for part in argv):
                    self.calls.append(list(argv))
                    return CommandResult(False, 1, "502 Bad Gateway")
                return super().__call__(argv, **kwargs)

        gh = _NoChecks(rest={"/pulls/123": self._PULL})
        rc, out, _ = self._merge(gh, argv_extra=("--transport", "rest"))
        payload = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertIn("unable to read the check rollup", payload["reason"])
        # And the refusal names the wire it actually failed on.
        self.assertEqual(payload["transport"], cli.TRANSPORT_REST)

    def test_a_failing_commit_status_blocks_the_merge_over_rest(self):
        # The non-Actions half of the rollup has to be able to fail a merge, not only to
        # make an empty one look green.
        gh = _GraphqlBlockedGh(
            rest={
                "/pulls/123": self._PULL,
                "/check-runs": '{"total_count": 0, "check_runs": []}',
                "/statuses": '[{"context": "jenkins", "state": "failure"}]',
            }
        )
        rc, out, _ = self._merge(gh, argv_extra=("--transport", "rest"))
        payload = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertEqual(payload["ci"]["state"], "fail")
        self.assertIn("CI is fail", payload["reason"])

    def test_an_unreadable_statuses_half_refuses_too(self):
        # Both halves, the same rule: a half that could not be read is not an empty half.
        class _NoStatuses(_GraphqlBlockedGh):
            def __call__(self, argv, **kwargs):
                if any("/statuses" in part for part in argv):
                    self.calls.append(list(argv))
                    return CommandResult(False, 1, "502 Bad Gateway")
                return super().__call__(argv, **kwargs)

        gh = _NoStatuses(rest={"/pulls/123": self._PULL, "/check-runs": self._CHECKS})
        rc, out, _ = self._merge(gh, argv_extra=("--transport", "rest"))
        self.assertEqual(rc, 1)
        self.assertIn("unable to read the commit statuses", json.loads(out)["reason"])

    def test_a_forced_rest_run_does_not_claim_graphql_is_unreachable(self):
        # `--transport rest` never probes, so the human line must not report a fact the
        # run did not establish — the wire is still named.
        gh = _GraphqlBlockedGh(
            rest={"/pulls/123": self._PULL, "/check-runs": self._CHECKS, "/statuses": "[]"}
        )
        _, out, _ = self._merge(gh, argv_extra=("--transport", "rest"), json_out=False)
        self.assertIn("transport: gh-rest", out)
        self.assertNotIn("unreachable", out)

    def test_a_refusal_after_the_fallback_names_rest_not_graphql(self):
        # The run started on GraphQL, the probe moved it to REST, and the REST read then
        # failed for its own reason. Reporting `gh-graphql` there names a wire the
        # failing call never touched.
        gh = _GraphqlBlockedGh(rest={"/pulls/123": "[]"})
        _, out, _ = self._merge(gh)
        self.assertEqual(json.loads(out)["transport"], cli.TRANSPORT_REST)

    def test_an_empty_rest_rollup_is_no_checks_not_a_pass(self):
        # The same rule the GraphQL rollup gets: nothing has reported for this head, so
        # the docs-only carve-out decides, not "CI is green".
        gh = _GraphqlBlockedGh(
            rest={"/pulls/123": self._PULL, "/check-runs": '{"check_runs": []}', "/statuses": "[]"}
        )
        rc, out, _ = self._merge(gh)
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(out)["ci"]["state"], "no-checks")


class TestCoreMerge(unittest.TestCase):
    def test_claim_and_release_cli(self):
        with tempfile.TemporaryDirectory() as d:
            rc_claim, out_claim, _ = run(
                [
                    "claim",
                    "--root",
                    d,
                    "--owner",
                    "agent-a",
                    "--json",
                    "merge",
                ]
            )
            rc_release, out_release, _ = run(
                [
                    "release",
                    "--root",
                    d,
                    "--owner",
                    "agent-a",
                    "--json",
                    "merge",
                ]
            )

        self.assertEqual(rc_claim, 0)
        self.assertEqual(json.loads(out_claim)["status"], "granted")
        self.assertEqual(rc_release, 0)
        self.assertEqual(json.loads(out_release)["status"], "released")

    def test_claim_denial_human_output_reports_holder(self):
        with tempfile.TemporaryDirectory() as d:
            rc_success, out_success, _ = run(["claim", "--root", d, "--owner", "agent-a", "ci"])
            run(["claim", "--root", d, "--owner", "agent-a", "merge"])
            rc, out, _ = run(["claim", "--root", d, "--owner", "agent-b", "merge"])

        self.assertEqual(rc_success, 0)
        self.assertIn("granted", out_success)
        self.assertEqual(rc, 1)
        self.assertIn("denied", out)
        self.assertIn("holder: agent-a", out)

    def test_release_non_owner_human_output_reports_holder(self):
        with tempfile.TemporaryDirectory() as d:
            run(["claim", "--root", d, "--owner", "agent-a", "ci"])
            rc_success, out_success, _ = run(["release", "--root", d, "--owner", "agent-a", "ci"])
            run(["claim", "--root", d, "--owner", "agent-a", "merge"])
            rc, out, _ = run(["release", "--root", d, "--owner", "agent-b", "merge"])

        self.assertEqual(rc_success, 0)
        self.assertIn("released", out_success)
        self.assertEqual(rc, 1)
        self.assertIn("not-owner", out)
        self.assertIn("holder: agent-a", out)

    def test_claim_and_release_human_output_omit_empty_holder(self):
        claim_result = Namespace(
            status="granted",
            resource="merge",
            owner="agent-a",
            holder=None,
            path="/tmp/merge.lock",
            granted=True,
            as_dict=lambda: {},
        )
        release_result = Namespace(
            status="missing",
            resource="merge",
            owner="agent-a",
            holder=None,
            path="/tmp/merge.lock",
            granted=False,
            as_dict=lambda: {},
        )
        with patch("keel.cli.lock.claim_resource", return_value=claim_result):
            rc_claim, out_claim, _ = run(["claim", "--owner", "agent-a", "merge"])
        with patch("keel.cli.lock.release_resource", return_value=release_result):
            rc_release, out_release, _ = run(["release", "--owner", "agent-a", "merge"])

        self.assertEqual(rc_claim, 0)
        self.assertNotIn("holder:", out_claim)
        self.assertEqual(rc_release, 0)
        self.assertNotIn("holder:", out_release)

    def test_worktree_remove_rejects_unregistered_path(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            worktree = root / "worktrees" / "issue-1"
            worktree.mkdir(parents=True)
            with patch("keel.cli.git.worktree_list", return_value=_proc(f"worktree {root}\n")):
                rc, _, err = run(["worktree-remove", "--root", d, str(worktree)])

        self.assertEqual(rc, 1)
        self.assertIn("not a registered git worktree", err)

    def test_worktree_remove_reports_list_failure(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            worktree = root / "worktrees" / "issue-1"
            worktree.mkdir(parents=True)
            with patch("keel.cli.git.worktree_list", return_value=_proc("bad list", ok=False)):
                rc, _, err = run(["worktree-remove", "--root", d, str(worktree)])

        self.assertEqual(rc, 1)
        self.assertIn("bad list", err)

    def test_worktree_remove_rejects_repo_root(self):
        with tempfile.TemporaryDirectory() as d:
            rc, _, err = run(["worktree-remove", "--root", d, d])

        self.assertEqual(rc, 1)
        self.assertIn("nested under the repository root", err)

    def test_worktree_remove_calls_git_after_validation(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            worktree = root / "worktrees" / "issue-1"
            worktree.mkdir(parents=True)
            with (
                patch("keel.cli.git.worktree_list", return_value=_proc(f"worktree {worktree}\n")),
                patch("keel.cli.git.worktree_remove", return_value=_proc("")),
            ):
                rc, out, _ = run(["worktree-remove", "--root", d, str(worktree)])

        self.assertEqual(rc, 0)
        self.assertIn("removed", out)

    def test_worktree_remove_json_and_failed_git_output(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            worktree = root / "worktrees" / "issue-1"
            worktree.mkdir(parents=True)
            with (
                patch("keel.cli.git.worktree_list", return_value=_proc(f"worktree {worktree}\n")),
                patch(
                    "keel.cli.git.worktree_remove", return_value=_proc("remove failed", ok=False)
                ),
            ):
                rc_json, out_json, _ = run(
                    [
                        "worktree-remove",
                        "--root",
                        d,
                        "--json",
                        str(worktree),
                    ]
                )
                rc_human, out_human, _ = run(["worktree-remove", "--root", d, str(worktree)])

        self.assertEqual(rc_json, 1)
        self.assertFalse(json.loads(out_json)["removed"])
        self.assertEqual(rc_human, 1)
        self.assertIn("remove failed", out_human)

    def test_merge_reports_missing_and_invalid_config(self):
        rc_missing, _, err_missing = run(
            [
                "merge",
                str(Path("missing.yaml")),
                "--pr",
                "1",
                "--approve-scope",
                "filesystem,git,github",
            ]
        )
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            f.write("extends: keel\n")
            bad = f.name
        self.addCleanup(os.unlink, bad)
        rc_bad, _, err_bad = run(
            [
                "merge",
                bad,
                "--pr",
                "1",
                "--approve-scope",
                "filesystem,git,github",
            ]
        )

        self.assertEqual(rc_missing, 1)
        self.assertIn("no such config", err_missing)
        self.assertEqual(rc_bad, 1)
        self.assertIn("missing required", err_bad)

    def test_merge_blocks_missing_capability_and_missing_consent(self):
        missing_report = runtime.CapabilityReport(
            (
                runtime.Capability("git", False, "missing", "test"),
                runtime.Capability("gh", False, "missing", "test"),
                runtime.Capability("gh-auth", False, "missing", "test"),
            )
        )
        with patch("keel.cli.runtime.detect", return_value=missing_report):
            rc_cap, _, err_cap = run(
                [
                    "merge",
                    str(PROJECTS / "keel.yaml"),
                    "--pr",
                    "123",
                ]
            )
        with patch("keel.cli.runtime.detect", return_value=_merge_capability_report()):
            rc_consent, _, err_consent = run(
                [
                    "merge",
                    str(PROJECTS / "keel.yaml"),
                    "--pr",
                    "123",
                ]
            )

        self.assertEqual(rc_cap, 1)
        self.assertIn("missing required", err_cap)
        self.assertEqual(rc_consent, 1)
        self.assertIn("operator consent required", err_consent)

    def test_merge_blocks_when_escalation_scope_is_not_approved(self):
        fake_report = _merge_capability_report()
        argv = _merge_args(json_out=True)
        argv.extend(
            [
                "--risk-tier",
                "tier-3",
                "--trust-signal",
                "low",
                "--escalation-side-effect",
                "secret_access",
            ]
        )
        with (
            patch("keel.cli.runtime.detect", return_value=fake_report),
            patch("keel.cli.lock.claim_resource") as claim_mock,
        ):
            rc, out, _ = run(argv)

        data = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertEqual(data["reason"], "operator escalation required")
        self.assertEqual(data["missing_scope"], ["secrets"])
        self.assertTrue(data["escalation"]["operator_required"])
        claim_mock.assert_not_called()

    def test_merge_human_blocks_when_escalation_scope_is_not_approved(self):
        fake_report = _merge_capability_report()
        argv = _merge_args()
        argv.extend(["--escalation-side-effect", "secret_access"])
        with patch("keel.cli.runtime.detect", return_value=fake_report):
            rc, _, err = run(argv)

        self.assertEqual(rc, 1)
        self.assertIn("operator escalation required", err)
        self.assertIn("secrets", err)

    def test_merge_reports_extension_problem_and_consent_env_error(self):
        fake_report = _merge_capability_report()
        with (
            patch("keel.cli.runtime.detect", return_value=fake_report),
            patch("keel.cli.load_extensions", return_value=({}, ["broken-extension"])),
            patch("keel.cli.window.is_merge_open", return_value=True),
            patch(
                "keel.cli.github.pr_merge_snapshot",
                return_value=_json_result(
                    {
                        "mergeStateStatus": "CLEAN",
                        "statusCheckRollup": [{"conclusion": "FAILURE"}],
                    }
                ),
            ),
        ):
            rc_ext, _, err_ext = run(_merge_args())
        with (
            patch("keel.cli.runtime.detect", return_value=fake_report),
            patch.dict("os.environ", {"KEEL_APPROVE_SCOPE": "filesystem,git,github"}, clear=True),
        ):
            rc_env, _, err_env = run(
                [
                    "merge",
                    str(PROJECTS / "keel.yaml"),
                    "--pr",
                    "123",
                    "--consent-mode",
                    "standing",
                ]
            )

        self.assertEqual(rc_ext, 1)
        self.assertIn("extension not loaded", err_ext)
        self.assertEqual(rc_env, 1)
        self.assertIn("KEEL_OPERATOR", err_env)

    def test_merge_blocks_red_ci_before_evidence(self):
        fake_report = _merge_capability_report()
        with (
            patch("keel.cli.runtime.detect", return_value=fake_report),
            patch("keel.cli.window.is_merge_open", return_value=True),
            patch(
                "keel.cli.github.pr_merge_snapshot",
                return_value=_json_result(
                    {
                        "headRefOid": "abc",
                        "mergeStateStatus": "CLEAN",
                        "statusCheckRollup": [{"conclusion": "FAILURE"}],
                    }
                ),
            ),
            patch("keel.cli._verify_merge_evidence") as evidence_mock,
        ):
            rc, out, _ = run(_merge_args(json_out=True))

        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(out)["ci"]["state"], "fail")
        evidence_mock.assert_not_called()

    def test_merge_blocks_an_empty_check_set_on_a_non_docs_pr(self):
        # An empty statusCheckRollup is "CI never ran", not "CI passed". Reading it as a
        # pass merged code no workflow ever built (#627). The carve-out is docs-only PRs,
        # where no workflow is expected to trigger — so a code PR with zero checks blocks.
        fake_report = _merge_capability_report()
        snapshot = _json_result(
            {
                "headRefOid": "abc",
                "mergeStateStatus": "CLEAN",
                "statusCheckRollup": [],
            }
        )
        with (
            patch("keel.cli.runtime.detect", return_value=fake_report),
            patch("keel.cli.window.is_merge_open", return_value=True),
            patch("keel.cli.github.pr_merge_snapshot", return_value=snapshot),
            patch(
                "keel.cli._verify_merge_evidence",
                return_value={"head_sha": "abc", "docs_only": False},
            ),
        ):
            rc, out, _ = run(_merge_args(json_out=True))

        payload = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertEqual(payload["ci"]["state"], "no-checks")
        self.assertFalse(payload["ci_no_checks_docs_only"])
        self.assertIn("empty check set", payload["reason"])

    def test_merge_allows_an_empty_check_set_on_a_docs_only_pr(self):
        fake_report = _merge_capability_report()
        snapshot = _json_result(
            {
                "headRefOid": "abc",
                "mergeStateStatus": "CLEAN",
                "statusCheckRollup": [],
            }
        )
        evidence = {
            "head_sha": "abc",
            "docs_only": True,
            "enforced": True,
            "verification": {"status": "pass", "missing": []},
        }
        with (
            patch("keel.cli.runtime.detect", return_value=fake_report),
            patch("keel.cli.window.is_merge_open", return_value=True),
            patch("keel.cli.github.pr_merge_snapshot", return_value=snapshot),
            patch("keel.cli._verify_merge_evidence", return_value=evidence),
            patch("keel.cli.ledger.gates_pass_for_head", return_value=(False, None)),
        ):
            rc, out, _ = run(_merge_args(json_out=True))

        payload = json.loads(out)
        # It gets past the CI check (the next gate, gates-for-head, is what stops it) —
        # which is the point: the empty check set alone did not block a docs-only PR.
        self.assertEqual(rc, 1)
        self.assertTrue(payload["ci_no_checks_docs_only"])
        self.assertIn("no gates-pass recorded", payload["reason"])

    def _merge_with_changed_files(self, changed):
        """Drive `keel merge` with a real evidence load, so the docs-only carve-out is
        computed by production code instead of handed in by the test.

        Patching `_verify_merge_evidence` (as the two tests above do) pins the *branch*
        in `_cmd_merge` but not the *value* that drives it — with that seam,
        `docs_only = True` is a green mutation and #627 is quietly re-opened. Patching
        one level deeper, at the artifact load, leaves `classify.is_docs_only` in the
        path.
        """
        artifacts = {
            "pr_body": "Closes #1",
            "pr_comments": [],
            "issue_comments": [],
            "pr_reviews": [],
            "issue": 1,
            "head_sha": "abc",
            "head_ref": "feature/x",
            "changed_files": changed,
            "pr_labels": ["keel:ship"],
        }
        snapshot = _json_result(
            {
                "headRefOid": "abc",
                "mergeStateStatus": "CLEAN",
                "statusCheckRollup": [],
            }
        )
        with (
            patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
            patch("keel.cli.window.is_merge_open", return_value=True),
            patch("keel.cli.github.pr_merge_snapshot", return_value=snapshot),
            patch("keel.cli._load_evidence_artifacts", return_value=artifacts),
            patch("keel.cli.ledger.gates_pass_for_head", return_value=(False, None)),
        ):
            rc, out, _ = run(_merge_args(json_out=True))
        return rc, json.loads(out)

    def test_the_docs_only_carve_out_is_computed_from_the_real_changed_files(self):
        # Every changed path is a docs path -> the empty check set is tolerated, and the
        # run proceeds to the next gate (gates-for-head, which is what stops it here).
        rc_docs, docs = self._merge_with_changed_files(["docs/keel/cli.md", "README.md"])
        # One code path is enough to withdraw the carve-out.
        rc_code, code = self._merge_with_changed_files(["docs/keel/cli.md", "src/keel/cli.py"])

        self.assertTrue(docs["ci_no_checks_docs_only"])
        # It cleared the CI check and was stopped by a later gate — which is the point.
        self.assertNotIn("empty check set", docs["reason"])
        self.assertFalse(code["ci_no_checks_docs_only"])
        self.assertIn("empty check set", code["reason"])
        self.assertEqual((rc_docs, rc_code), (1, 1))

    def test_an_unreadable_or_empty_changeset_never_earns_the_carve_out(self):
        # The carve-out is the one place an empty CI check set is tolerated, so "we could
        # not see what changed" must not buy it.
        for changed in ([], None):
            with self.subTest(changed=changed):
                rc, payload = self._merge_with_changed_files(changed)
                self.assertEqual(rc, 1)
                self.assertFalse(payload["ci_no_checks_docs_only"])
                self.assertIn("empty check set", payload["reason"])

    def test_the_merge_gate_reads_the_evidence_knobs_from_config(self):
        # #633 pinned these two wires on the `evidence-verify` path but not on the copy
        # inside `_verify_merge_evidence` — the merge-gate one, i.e. the safety-critical
        # of the two. An operator who tightens either knob in config had no proof it
        # reached `keel merge`.
        config = _write_raw(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
            "repo: acme/example\ngates: [build]\nknobs:\n  build_gate_cmd: 'true'\n"
            "  evidence_gate_label: 'acme:reviewed'\n"
            "  evidence_require_distinct_vendors: true\n"
        )
        args = Namespace(
            path=config,
            root=str(REPO_ROOT),
            pr=300,
            reviewers=None,
            review_comments="inline",
            jury=False,
            no_jury=True,
            jury_advisory=False,
            jury_vendors=None,
            require_distinct_vendors=False,
            gate_label=None,
            waiver_label=None,
            deferral=[],
            phase="pre-merge",
            require_armed=False,
            dry_run=False,
            issue=None,
        )
        # Two LGTMs from the *same* vendor: only a live `require_distinct_vendors`
        # turns that into a finding, so the finding is the knob's observable effect.
        same_vendor = [
            _trusted_comment(
                "keel.review-verdict.v1\nreviewer: a\nvendor: claude\nhead: abc\nVerdict: LGTM"
            ),
            _trusted_comment(
                "keel.review-verdict.v1\nreviewer: b\nvendor: claude\nhead: abc\nVerdict: LGTM"
            ),
        ]
        artifacts = {
            "pr_body": "Closes #1",
            "pr_comments": same_vendor,
            "issue_comments": [],
            "pr_reviews": [],
            "issue": 1,
            "head_sha": "abc",
            "head_ref": "feature/x",
            "changed_files": ["src/keel/cli.py"],
            "pr_labels": ["acme:reviewed"],
        }
        with patch("keel.cli._load_evidence_artifacts", return_value=artifacts):
            payload = cli._verify_merge_evidence(args, cli.cfg.load_config(config))

        # The configured label armed the gate — the built-in default would not have.
        self.assertEqual(payload["gate_label"], "acme:reviewed")
        self.assertTrue(payload["enforced"])
        self.assertTrue(
            any(
                f["id"] == "review-vendor-distinctness" for f in payload["verification"]["findings"]
            ),
            payload["verification"]["findings"],
        )

    def test_the_merge_gate_arms_from_the_prs_ship_run_ledger_record(self):
        # The copy of the arming decision inside `_verify_merge_evidence` never received
        # the ledger record it had just loaded, so signal 7 could not arm the merge gate
        # (docs audit 2026-09-29). No other signal is present: no label, a non-ship
        # branch, no comments.
        args = Namespace(
            path=str(PROJECTS / "example-android.yaml"),
            root=str(REPO_ROOT),
            pr=300,
            reviewers=None,
            review_comments="inline",
            jury=False,
            no_jury=True,
            jury_advisory=False,
            gate_label=None,
            waiver_label=None,
            issue=None,
        )
        artifacts = {
            "pr_body": "Closes #1",
            "pr_comments": [],
            "issue_comments": [],
            "pr_reviews": [],
            "issue": 1,
            "head_sha": "abc",
            "head_ref": "feature/x",
            "changed_files": ["src/keel/cli.py"],
            "pr_labels": [],
        }
        record = {"record_type": "ship_run", "run_id": "R-300", "pull_request": {"number": 300}}
        config = cli.cfg.load_config(args.path)
        for loaded, expected in ((record, "ship-run-ledger"), (None, "no-ship-provenance")):
            with (
                self.subTest(expected),
                patch("keel.cli._load_evidence_artifacts", return_value=artifacts),
                patch("keel.cli._merge_ledger_record", return_value=loaded),
            ):
                payload = cli._verify_merge_evidence(args, config)
            self.assertEqual(payload["gate"]["reason"], expected)
            self.assertIs(payload["enforced"], loaded is not None)

    def test_merge_blocks_closed_window_snapshot_error_and_dirty_state(self):
        fake_report = _merge_capability_report()
        with (
            patch("keel.cli.runtime.detect", return_value=fake_report),
            patch("keel.cli.window.is_merge_open", return_value=False),
        ):
            rc_window, out_window, _ = run(_merge_args(json_out=True))
        with (
            patch("keel.cli.runtime.detect", return_value=fake_report),
            patch("keel.cli.window.is_merge_open", return_value=True),
            patch("keel.cli.github.pr_merge_snapshot", return_value=_proc("gh failed", ok=False)),
            # The endpoint answers; this `gh` failure is about the pull request, so the
            # refusal stands rather than being re-asked over REST (#1175).
            patch("keel.cli.github.graphql_available", return_value=True),
        ):
            rc_snapshot, out_snapshot, _ = run(_merge_args(json_out=True))
        with (
            patch("keel.cli.runtime.detect", return_value=fake_report),
            patch("keel.cli.window.is_merge_open", return_value=True),
            patch(
                "keel.cli.github.pr_merge_snapshot",
                return_value=_json_result(
                    {
                        "mergeStateStatus": "DIRTY",
                        "statusCheckRollup": [{"conclusion": "SUCCESS"}],
                    }
                ),
            ),
        ):
            rc_dirty, out_dirty, _ = run(_merge_args(json_out=True))

        self.assertEqual(rc_window, 1)
        self.assertIn("merge window is closed", json.loads(out_window)["reason"])
        self.assertEqual(rc_snapshot, 1)
        self.assertIn("unable to read", json.loads(out_snapshot)["reason"])
        self.assertEqual(rc_dirty, 1)
        self.assertIn("merge conflicts with", json.loads(out_dirty)["reason"])

    def test_merge_hotfix_records_window_bypass(self):
        fake_report = _merge_capability_report()
        with (
            patch("keel.cli.runtime.detect", return_value=fake_report),
            patch(
                "keel.cli.github.pr_merge_snapshot",
                return_value=_json_result(
                    {
                        "headRefOid": "abc",
                        "mergeStateStatus": "CLEAN",
                        "statusCheckRollup": [{"conclusion": "SUCCESS"}],
                    }
                ),
            ),
            patch(
                "keel.cli._verify_merge_evidence",
                return_value={
                    "head_sha": "abc",
                    "enforced": True,
                    "verification": {"status": "pass", "missing": []},
                },
            ),
            patch(
                "keel.cli.github.issue_facts",
                return_value=_proc(
                    json.dumps({"title": "hotfix: patch the boot loop", "labels": []})
                ),
            ),
        ):
            argv = _merge_args(json_out=True, dry_run=True)
            argv += ["--hotfix", "--blocker-rule", "blocker-title-regex", "--issue", "42"]
            rc, out, _ = run(argv)

        payload = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertTrue(payload["window"]["bypassed"])
        self.assertEqual(payload["hotfix_justification"]["kind"], "matched-rule")
        self.assertEqual(payload["hotfix_justification"]["rule_id"], "blocker-title-regex")

    def test_merge_hotfix_matched_rule_refused_without_issue(self):
        # Security-load-bearing: an agent omitting --issue and passing a
        # fabricated --issue-title must NOT be able to self-justify a window
        # bypass — the matched-rule path requires host-authoritative facts.
        fake_report = _merge_capability_report()
        with patch("keel.cli.runtime.detect", return_value=fake_report):
            argv = _merge_args(dry_run=True)
            argv += [
                "--hotfix",
                "--blocker-rule",
                "blocker-title-regex",
                "--issue-title",
                "hotfix: x",
            ]
            rc, _, err = run(argv)
        self.assertEqual(rc, 1)
        self.assertIn("host-authoritative", err)
        self.assertIn("--operator-override", err)

    def test_merge_hotfix_matched_rule_refused_when_fetch_not_authoritative(self):
        # --issue given but the live fetch fails (non-dict / error) → facts are
        # not host-authoritative → matched-rule refused.
        fake_report = _merge_capability_report()
        with (
            patch("keel.cli.runtime.detect", return_value=fake_report),
            patch("keel.cli.github.issue_facts", return_value=_proc("offline", ok=False)),
        ):
            argv = _merge_args(dry_run=True)
            argv += [
                "--hotfix",
                "--blocker-rule",
                "blocker-title-regex",
                "--issue",
                "42",
                "--issue-title",
                "hotfix: x",
            ]
            rc, _, err = run(argv)
        self.assertEqual(rc, 1)
        self.assertIn("host-authoritative", err)

    def test_merge_hotfix_refused_without_justification(self):
        fake_report = _merge_capability_report()
        with (
            patch("keel.cli.runtime.detect", return_value=fake_report),
            patch(
                "keel.cli.github.pr_merge_snapshot",
                return_value=_json_result(
                    {
                        "mergeStateStatus": "CLEAN",
                        "statusCheckRollup": [{"conclusion": "SUCCESS"}],
                    }
                ),
            ),
        ):
            argv = _merge_args(json_out=True, dry_run=True)
            argv.append("--hotfix")
            rc, out, _ = run(argv)
        payload = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertEqual(payload["reason"], "hotfix justification required")
        self.assertIsNone(payload["hotfix_justification"])

    def test_merge_hotfix_refused_for_non_matching_rule(self):
        fake_report = _merge_capability_report()
        with (
            patch("keel.cli.runtime.detect", return_value=fake_report),
            patch(
                "keel.cli.github.issue_facts",
                return_value=_proc(json.dumps({"title": "routine docs tidy", "labels": []})),
            ),
        ):
            argv = _merge_args(dry_run=True)
            argv += ["--hotfix", "--blocker-rule", "blocker-title-regex", "--issue", "42"]
            rc, _, err = run(argv)
        self.assertEqual(rc, 1)
        self.assertIn("did not match", err)

    def test_merge_hotfix_refused_for_unknown_rule(self):
        fake_report = _merge_capability_report()
        with (
            patch("keel.cli.runtime.detect", return_value=fake_report),
            patch(
                "keel.cli.github.issue_facts",
                return_value=_proc(json.dumps({"title": "hotfix: x", "labels": []})),
            ),
        ):
            argv = _merge_args(dry_run=True)
            argv += ["--hotfix", "--blocker-rule", "no-such-rule", "--issue", "42"]
            rc, _, err = run(argv)
        self.assertEqual(rc, 1)
        self.assertIn("unknown blocker rule", err)

    def test_merge_hotfix_operator_override(self):
        fake_report = _merge_capability_report()
        with (
            patch("keel.cli.runtime.detect", return_value=fake_report),
            patch(
                "keel.cli.github.pr_merge_snapshot",
                return_value=_json_result(
                    {
                        "headRefOid": "abc",
                        "mergeStateStatus": "CLEAN",
                        "statusCheckRollup": [{"conclusion": "SUCCESS"}],
                    }
                ),
            ),
            patch(
                "keel.cli._verify_merge_evidence",
                return_value={
                    "head_sha": "abc",
                    "enforced": True,
                    "verification": {"status": "pass", "missing": []},
                },
            ),
        ):
            argv = _merge_args(json_out=True, dry_run=True)
            argv += ["--hotfix", "--operator-override"]
            rc, out, _ = run(argv)
        payload = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(payload["hotfix_justification"]["kind"], "operator-override")
        self.assertEqual(payload["hotfix_justification"]["operator"], "tester")

    def test_merge_hotfix_refused_on_invalid_blocker_rules(self):
        fake_report = _merge_capability_report()
        bad = _write_raw(
            "extends: keel\ncore_version: 1.0.0\nbase_branch: main\nrepo: tmp\n"
            "gates: [build]\nknobs:\n  build_gate_cmd: 'true'\n"
            "policy_pack:\n  name: x\n  blocker_rules:\n"
            "    - id: bad\n      kind: title-regex\n      pattern: '('\n"
        )
        with (
            patch("keel.cli.runtime.detect", return_value=fake_report),
            patch(
                "keel.cli.github.pr_merge_snapshot",
                return_value=_json_result(
                    {
                        "mergeStateStatus": "CLEAN",
                        "statusCheckRollup": [{"conclusion": "SUCCESS"}],
                    }
                ),
            ),
        ):
            argv = [
                "merge",
                bad,
                "--root",
                str(REPO_ROOT),
                "--pr",
                "123",
                "--approve-scope",
                "filesystem,git,github",
                "--operator",
                "tester",
                "--json",
                "--dry-run",
                "--hotfix",
                "--blocker-rule",
                "bad",
                "--issue-title",
                "hotfix: x",
            ]
            rc, out, _ = run(argv)
        payload = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertEqual(payload["reason"], "hotfix justification required")

    def test_merge_operator_override_requires_named_operator(self):
        fake_report = _merge_capability_report()
        with (
            patch("keel.cli.runtime.detect", return_value=fake_report),
            patch(
                "keel.cli.github.pr_merge_snapshot",
                return_value=_json_result(
                    {
                        "mergeStateStatus": "CLEAN",
                        "statusCheckRollup": [{"conclusion": "SUCCESS"}],
                    }
                ),
            ),
        ):
            argv = [
                "merge",
                str(PROJECTS / "keel.yaml"),
                "--root",
                str(REPO_ROOT),
                "--pr",
                "123",
                "--approve-scope",
                "filesystem,git,github",
                "--json",
                "--dry-run",
                "--hotfix",
                "--operator-override",
            ]
            rc, out, _ = run(argv)
        payload = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertEqual(payload["reason"], "hotfix justification required")

    def test_merge_blocks_pending_ci_and_non_enforced_evidence(self):
        fake_report = _merge_capability_report()
        with (
            patch("keel.cli.runtime.detect", return_value=fake_report),
            patch("keel.cli.window.is_merge_open", return_value=True),
            patch(
                "keel.cli.github.pr_merge_snapshot",
                return_value=_json_result(
                    {
                        "mergeStateStatus": "CLEAN",
                        "statusCheckRollup": [{"status": "IN_PROGRESS"}],
                    }
                ),
            ),
        ):
            rc_pending, out_pending, _ = run(_merge_args(json_out=True))
        with (
            patch("keel.cli.runtime.detect", return_value=fake_report),
            patch("keel.cli.window.is_merge_open", return_value=True),
            patch(
                "keel.cli.github.pr_merge_snapshot",
                return_value=_json_result(
                    {
                        "headRefOid": "abc",
                        "mergeStateStatus": "CLEAN",
                        "statusCheckRollup": [{"conclusion": "SUCCESS"}],
                    }
                ),
            ),
            patch(
                "keel.cli._verify_merge_evidence",
                return_value={
                    "head_sha": "abc",
                    "enforced": False,
                    "verification": {"status": "pass", "missing": []},
                },
            ),
        ):
            rc_evidence, out_evidence, _ = run(_merge_args(json_out=True))

        self.assertEqual(rc_pending, 1)
        self.assertEqual(json.loads(out_pending)["ci"]["state"], "pending")
        self.assertEqual(rc_evidence, 1)
        self.assertIn("not enforced", json.loads(out_evidence)["reason"])

    def test_merge_blocks_missing_evidence(self):
        fake_report = _merge_capability_report()
        with (
            patch("keel.cli.runtime.detect", return_value=fake_report),
            patch("keel.cli.window.is_merge_open", return_value=True),
            patch(
                "keel.cli.github.pr_merge_snapshot",
                return_value=_json_result(
                    {
                        "headRefOid": "abc",
                        "mergeStateStatus": "CLEAN",
                        "statusCheckRollup": [{"conclusion": "SUCCESS"}],
                    }
                ),
            ),
            patch(
                "keel.cli._verify_merge_evidence",
                return_value={
                    "head_sha": "abc",
                    "enforced": True,
                    "verification": {"status": "fail", "missing": ["review-verdict-1"]},
                },
            ),
        ):
            rc, out, _ = run(_merge_args(json_out=True))

        self.assertEqual(rc, 1)
        self.assertIn("missing evidence", json.loads(out)["reason"])

    def test_merge_names_a_blocking_finding_with_nothing_missing(self):
        """#1420: verdicts all posted, the PR unlabelled — the refusal read
        `missing evidence: ` and named nothing. It names the finding now."""
        message = "PR is missing a mandatory agent:<vendor> attribution label."
        verification = {
            "status": "fail",
            "missing": [],
            "findings": [
                {"id": "attribution-label", "severity": "major", "message": message},
                {"id": "advice", "severity": "minor", "message": "not blocking"},
            ],
        }
        with (
            patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
            patch("keel.cli.window.is_merge_open", return_value=True),
            patch(
                "keel.cli.github.pr_merge_snapshot",
                return_value=_json_result(
                    {
                        "headRefOid": "abc",
                        "mergeStateStatus": "CLEAN",
                        "statusCheckRollup": [{"conclusion": "SUCCESS"}],
                    }
                ),
            ),
            patch(
                "keel.cli._verify_merge_evidence",
                return_value={"head_sha": "abc", "enforced": True, "verification": verification},
            ),
        ):
            rc, out, _ = run(_merge_args(json_out=True))

        self.assertEqual(rc, 1)
        self.assertEqual(
            json.loads(out)["reason"], f"blocking finding(s): attribution-label: {message}"
        )

    def test_merge_refuses_a_pull_request_its_reviewers_rejected(self):
        """#1426, end to end: `keel merge` reads each verdict's `Verdict:` line.

        Every verdict here is trusted, pinned to the head and substantive — what the gate
        counted before — and every one requests changes. The real verification runs on
        them (only the fetch is stubbed), and the refusal names each reviewer.
        """

        def verdict(reviewer: str) -> dict:
            return {
                "body": artifacts.render_review_verdict(
                    reviewer=reviewer,
                    head_sha="abc",
                    verdict="REQUEST_CHANGES",
                    vendor=reviewer,
                    scope="Checked `src/keel/cli.py` and tests/test_cli.py.",
                ),
                "author_association": "OWNER",
            }

        artifact = {
            "pr_body": "Closes #265",
            "pr_comments": [verdict("alpha"), verdict("beta"), verdict("gamma")],
            "issue_comments": [],
            "pr_reviews": [],
            "issue": 265,
            "head_sha": "abc",
            "changed_files": ["src/keel/cli.py"],
            "pr_labels": ["keel:ship", "agent:claude"],
        }
        with (
            patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
            patch("keel.cli.window.is_merge_open", return_value=True),
            patch(
                "keel.cli.github.pr_merge_snapshot",
                return_value=_json_result(
                    {
                        "headRefOid": "abc",
                        "mergeStateStatus": "CLEAN",
                        "statusCheckRollup": [{"conclusion": "SUCCESS"}],
                    }
                ),
            ),
            patch("keel.cli._load_evidence_artifacts", return_value=artifact),
            patch("keel.cli.github.merge_pr") as merge_pr,
            patch("keel.cli.github.rest_merge_pr") as rest_merge_pr,
        ):
            rc, out, _ = run(_merge_args(json_out=True))

        self.assertEqual(rc, 1)
        merge_pr.assert_not_called()
        rest_merge_pr.assert_not_called()
        reason = json.loads(out)["reason"]
        for reviewer in ("alpha", "beta", "gamma"):
            self.assertIn(
                f"review-verdict-not-approved: {reviewer} requests changes at abc.", reason
            )

    def test_merge_refuses_a_pull_request_its_jury_rejected(self):
        """#1429, end to end: `keel merge` reads the jury verdict's consensus line.

        Three approving reviews and a trusted, head-pinned jury verdict — everything the
        gate asked for before — but the panel's consensus is `REQUEST_CHANGES`. The real
        verification runs (only the fetch is stubbed) and the refusal names it.
        """

        def verdict(reviewer: str) -> dict:
            return {
                "body": artifacts.render_review_verdict(
                    reviewer=reviewer,
                    head_sha="abc",
                    verdict="LGTM",
                    vendor=reviewer,
                    scope="Checked `src/keel/cli.py` and tests/test_cli.py.",
                ),
                "author_association": "OWNER",
            }

        jury_verdict = {
            "body": artifacts.render_jury_verdict(
                head_sha="abc",
                participants=("alpha (anthropic)", "beta (google)"),
                verdict="REQUEST_CHANGES",
            ),
            "author_association": "OWNER",
        }
        artifact = {
            "pr_body": "Closes #265",
            "pr_comments": [verdict("alpha"), verdict("beta"), verdict("gamma"), jury_verdict],
            "issue_comments": [],
            "pr_reviews": [],
            "issue": 265,
            "head_sha": "abc",
            "changed_files": ["src/keel/cli.py"],
            "pr_labels": ["keel:ship", "agent:claude"],
        }
        with (
            patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
            patch("keel.cli.window.is_merge_open", return_value=True),
            patch(
                "keel.cli.github.pr_merge_snapshot",
                return_value=_json_result(
                    {
                        "headRefOid": "abc",
                        "mergeStateStatus": "CLEAN",
                        "statusCheckRollup": [{"conclusion": "SUCCESS"}],
                    }
                ),
            ),
            patch("keel.cli._load_evidence_artifacts", return_value=artifact),
            patch("keel.cli.github.merge_pr") as merge_pr,
            patch("keel.cli.github.rest_merge_pr") as rest_merge_pr,
            tempfile.TemporaryDirectory() as tmp,
        ):
            # The `keel init` scaffold's shape: no `jury` gate, so a tier-3 change resolves
            # the jury as gating and nothing but this comment stands for the panel.
            project = Path(tmp) / "project.yaml"
            project.write_text(
                "extends: keel\n"
                "core_version: '^1.0'\n"
                "base_branch: main\n"
                "owner: acme\n"
                "repo: widget\n"
                "gates: [build, lint]\n"
                "knobs:\n"
                "  build_gate_cmd: 'true'\n"
                "  lint_cmd: 'true'\n"
                "  tier3_globs: ['src/**']\n",
                encoding="utf-8",
            )
            argv = _merge_args(root=tmp, json_out=True)
            argv[1] = str(project)
            rc, out, _ = run(argv)

        self.assertEqual(rc, 1)
        merge_pr.assert_not_called()
        rest_merge_pr.assert_not_called()
        self.assertIn(
            "jury-verdict-not-approved: the jury's consensus at abc is REQUEST_CHANGES, "
            "not an approval.",
            json.loads(out)["reason"],
        )

    def test_merge_allows_projects_without_configured_window(self):
        fake_report = _merge_capability_report()
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            f.write(
                "extends: keel\n"
                "core_version: '^1.0'\n"
                "base_branch: main\n"
                "knobs:\n"
                "  build_gate_cmd: make test\n"
            )
            path = f.name
        self.addCleanup(os.unlink, path)
        with (
            patch("keel.cli.runtime.detect", return_value=fake_report),
            patch(
                "keel.cli.github.pr_merge_snapshot",
                return_value=_json_result(
                    {
                        "headRefOid": "abc",
                        "mergeStateStatus": "CLEAN",
                        "statusCheckRollup": [{"conclusion": "SUCCESS"}],
                    }
                ),
            ),
            patch(
                "keel.cli._verify_merge_evidence",
                return_value={
                    "head_sha": "abc",
                    "enforced": True,
                    "verification": {"status": "pass", "missing": []},
                },
            ),
            patch("keel.cli.ledger.read_records", return_value=[]),
            patch("keel.cli.ledger.gates_pass_for_head", return_value=(True, {"run_id": "RUN-1"})),
        ):
            rc, out, _ = run(
                [
                    "merge",
                    path,
                    "--root",
                    str(REPO_ROOT),
                    "--pr",
                    "123",
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                    "--dry-run",
                    "--json",
                ]
            )

        self.assertEqual(rc, 0)
        self.assertIsNone(json.loads(out)["window"])

    def test_merge_blocks_when_lock_is_already_claimed(self):
        fake_report = _merge_capability_report()
        with tempfile.TemporaryDirectory() as d:
            cli.lock.claim_resource(cli._lock_root(d), "merge", owner="other")
            with patch("keel.cli.runtime.detect", return_value=fake_report):
                rc, out, _ = run(_merge_args(root=d, json_out=True))

        data = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertEqual(data["lock"]["status"], "denied")

    def test_merge_dry_run_passes_after_lock_window_ci_and_evidence(self):
        fake_report = _merge_capability_report()
        with (
            patch("keel.cli.runtime.detect", return_value=fake_report),
            patch("keel.cli.window.is_merge_open", return_value=True),
            patch(
                "keel.cli.github.pr_merge_snapshot",
                return_value=_json_result(
                    {
                        "headRefOid": "abc",
                        "mergeStateStatus": "CLEAN",
                        "statusCheckRollup": [{"conclusion": "SUCCESS"}],
                    }
                ),
            ),
            patch(
                "keel.cli._verify_merge_evidence",
                return_value={
                    "head_sha": "abc",
                    "enforced": True,
                    "verification": {"status": "pass", "missing": []},
                },
            ) as evidence_mock,
            patch("keel.cli.ledger.read_records", return_value=[]),
            patch("keel.cli.ledger.gates_pass_for_head", return_value=(True, {"run_id": "RUN-1"})),
            patch("keel.cli.github.merge_pr") as merge_mock,
        ):
            rc, out, _ = run(_merge_args(json_out=True, dry_run=True))

        self.assertEqual(rc, 0)
        self.assertFalse(json.loads(out)["merged"])
        self.assertTrue(json.loads(out)["gates_sha"]["matched"])
        merge_mock.assert_not_called()
        self.assertEqual(evidence_mock.call_args.kwargs["phase"], cli.evidence.PHASE_PRE_MERGE)

    def test_merge_reports_and_refuses_on_the_comment_consensus_followup(self):
        """#1570: the follow-up record rides the payload, and a filing failure refuses."""
        fake_report = _merge_capability_report()
        followup = {"head_sha": "abc", "findings": ["minor: x"], "issue": None}
        for error, expected_rc in ((None, 0), ("could not file the follow-up issue: x", 1)):
            with self.subTest(error=error):
                with (
                    patch("keel.cli.runtime.detect", return_value=fake_report),
                    patch("keel.cli.window.is_merge_open", return_value=True),
                    patch(
                        "keel.cli.github.pr_merge_snapshot",
                        return_value=_json_result(
                            {
                                "headRefOid": "abc",
                                "mergeStateStatus": "CLEAN",
                                "statusCheckRollup": [{"conclusion": "SUCCESS"}],
                            }
                        ),
                    ),
                    patch(
                        "keel.cli._verify_merge_evidence",
                        return_value={
                            "head_sha": "abc",
                            "enforced": True,
                            "verification": {"status": "pass", "missing": []},
                        },
                    ),
                    patch("keel.cli.ledger.read_records", return_value=[]),
                    patch(
                        "keel.cli.ledger.gates_pass_for_head",
                        return_value=(True, {"run_id": "RUN-1"}),
                    ),
                    patch(
                        "keel.cli._comment_consensus_followup", return_value=(followup, error)
                    ) as followup_mock,
                    patch("keel.cli.github.merge_pr") as merge_mock,
                ):
                    rc, out, _ = run(_merge_args(json_out=True, dry_run=True))
                data = json.loads(out)
                self.assertEqual(rc, expected_rc)
                self.assertEqual(data["comment_consensus_followup"], followup)
                self.assertEqual(followup_mock.call_args.args[3], "abc")
                merge_mock.assert_not_called()
                if error:
                    self.assertEqual(data["reason"], error)

    def test_merge_executes_and_reports_gh_merge_failure(self):
        fake_report = _merge_capability_report()
        with (
            patch("keel.cli.runtime.detect", return_value=fake_report),
            patch("keel.cli.window.is_merge_open", return_value=True),
            patch(
                "keel.cli.github.pr_merge_snapshot",
                return_value=_json_result(
                    {
                        "headRefOid": "abc",
                        "mergeStateStatus": "CLEAN",
                        "statusCheckRollup": [{"conclusion": "SUCCESS"}],
                    }
                ),
            ),
            patch(
                "keel.cli._verify_merge_evidence",
                return_value={
                    "head_sha": "abc",
                    "enforced": True,
                    "verification": {"status": "pass", "missing": []},
                },
            ),
            patch("keel.cli.ledger.read_records", return_value=[]),
            patch("keel.cli.ledger.gates_pass_for_head", return_value=(True, {"run_id": "RUN-1"})),
            patch("keel.cli.github.merge_pr", return_value=_proc("merge failed", ok=False)),
        ):
            rc_fail, out_fail, _ = run(_merge_args(json_out=True))
        with (
            patch("keel.cli.runtime.detect", return_value=fake_report),
            patch("keel.cli.window.is_merge_open", return_value=True),
            patch(
                "keel.cli.github.pr_merge_snapshot",
                return_value=_json_result(
                    {
                        "headRefOid": "abc",
                        "mergeStateStatus": "CLEAN",
                        "statusCheckRollup": [{"conclusion": "SUCCESS"}],
                    }
                ),
            ),
            patch(
                "keel.cli._verify_merge_evidence",
                return_value={
                    "head_sha": "abc",
                    "enforced": True,
                    "verification": {"status": "pass", "missing": []},
                },
            ),
            patch("keel.cli.ledger.read_records", return_value=[]),
            patch("keel.cli.ledger.gates_pass_for_head", return_value=(True, {"run_id": "RUN-1"})),
            patch(
                "keel.cli._merge_drift_report",
                return_value={"status": "clean", "reason": "no overtaking merge"},
            ),
            patch("keel.cli.github.merge_pr", return_value=_proc("merged")),
        ):
            rc_ok, out_ok, _ = run(_merge_args(json_out=True))

        self.assertEqual(rc_fail, 1)
        self.assertEqual(json.loads(out_fail)["reason"], "gh merge failed")
        self.assertEqual(rc_ok, 0)
        self.assertTrue(json.loads(out_ok)["merged"])

    def _merge_success_patches(self):
        """The patch stack every merge that reaches the post-merge check needs."""
        return (
            patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
            patch("keel.cli.window.is_merge_open", return_value=True),
            patch(
                "keel.cli.github.pr_merge_snapshot",
                return_value=_json_result(
                    {
                        "headRefOid": "abc",
                        "mergeStateStatus": "CLEAN",
                        "statusCheckRollup": [{"conclusion": "SUCCESS"}],
                    }
                ),
            ),
            patch(
                "keel.cli._verify_merge_evidence",
                return_value={
                    "head_sha": "abc",
                    "enforced": True,
                    "verification": {"status": "pass", "missing": []},
                },
            ),
            patch("keel.cli.ledger.read_records", return_value=[]),
            patch("keel.cli.ledger.gates_pass_for_head", return_value=(True, {"run_id": "RUN-1"})),
            patch("keel.cli.github.merge_pr", return_value=_proc("merged")),
        )

    def test_a_landed_merge_is_checked_for_drift(self):
        """#934: verify-merge was documented as running after s10 and wired to nothing.

        Asserted at the call site, not against the docs — the prose in
        `ship.md` claiming this ran was true-looking and false for months, which
        is how a stale-base squash reverted #811 on main for six days.
        """
        with contextlib.ExitStack() as stack:
            for p in self._merge_success_patches():
                stack.enter_context(p)
            drift = stack.enter_context(
                patch(
                    "keel.cli._merge_drift_report",
                    return_value={"status": "clean", "reason": "no overtaking merge"},
                )
            )
            rc, out, _ = run(_merge_args(json_out=True))
            rc_human, out_human, _ = run(_merge_args())

        self.assertEqual(rc, 0)
        self.assertEqual(drift.call_count, 2)
        self.assertEqual(json.loads(out)["merge_verification"]["status"], "clean")
        # A clean result still says so on one line — a check that reports nothing
        # when it passes is indistinguishable from one that did not run, which is
        # the whole shape of this issue.
        self.assertEqual(rc_human, 0)
        self.assertIn("drift  : clean", out_human)

    def test_the_graphql_merge_is_pinned_to_the_head_it_checked(self):
        # `--match-head-commit`: GitHub refuses the merge if the head moved after the checks.
        with contextlib.ExitStack() as stack:
            for p in self._merge_success_patches():
                stack.enter_context(p)
            stack.enter_context(patch("keel.cli._merge_drift_report", return_value={}))
            merge = stack.enter_context(patch("keel.cli.github.merge_pr"))
            merge.return_value = _proc("merged")
            rc, _, _ = run(_merge_args(json_out=True))
        self.assertEqual(rc, 0)
        self.assertEqual(merge.call_args.kwargs["head_sha"], "abc")

    def _merge_across_two_reads(self, snapshot_head, evidence_head):
        """`keel merge` where the snapshot and the evidence load saw the given heads."""
        snapshot = {"mergeStateStatus": "CLEAN", "statusCheckRollup": [{"conclusion": "SUCCESS"}]}
        if snapshot_head is not None:
            snapshot["headRefOid"] = snapshot_head
        with (
            patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
            patch("keel.cli.window.is_merge_open", return_value=True),
            patch("keel.cli.github.pr_merge_snapshot", return_value=_json_result(snapshot)),
            patch(
                "keel.cli._verify_merge_evidence",
                return_value={
                    "head_sha": evidence_head,
                    # What a capture landing on top of the reviewed head covers.
                    "covered_heads": ["reviewed"],
                    "enforced": True,
                    "verification": {"status": "pass", "missing": []},
                },
            ),
            patch("keel.cli.ledger.gates_pass_for_head", return_value=(True, {})) as gates,
            patch("keel.cli.github.merge_pr") as merge,
            patch("keel.cli.github.rest_merge_pr") as rest_merge,
        ):
            rc, out, _ = run(_merge_args(json_out=True))
        return rc, json.loads(out), gates, (merge, rest_merge)

    def test_a_head_that_moved_between_the_two_reads_is_not_merged(self):
        """The snapshot and the evidence load each read the head; they must name one commit.

        The covered set is walked from the evidence head and was applied to the gates-pass
        lookup for the snapshot head — so with the branch at unreviewed code for the first
        read and at a capture landing for the second, the reviewed head's gates-pass
        answered for the unreviewed one, and the merge pinned to it landed it.
        """
        rc, payload, gates, merges = self._merge_across_two_reads("unreviewed", "landing")
        self.assertEqual(rc, 1)
        self.assertIn("head changed while it was being checked", payload["reason"])
        self.assertIn("(unreviewed, then landing)", payload["reason"])
        self.assertFalse(payload["merged"])
        gates.assert_not_called()
        for merge in merges:
            merge.assert_not_called()

    def test_a_head_neither_read_could_name_is_not_merged(self):
        # Equal is not enough: two unreadable heads agree, and a merge pinned to nothing is
        # the unpinned merge this closes.
        rc, payload, gates, merges = self._merge_across_two_reads(None, None)
        self.assertEqual(rc, 1)
        self.assertIn("(unreadable, then unreadable)", payload["reason"])
        gates.assert_not_called()
        for merge in merges:
            merge.assert_not_called()

    def test_drift_after_a_landed_merge_exits_three_and_names_the_pr(self):
        """Distinct from 1: the merge succeeded, so "fail" would invite a retry.

        3 says it landed *and* may have written over someone else's work — the
        operator has to act, and cannot act on a merge they think did not happen.
        """
        report = {
            "status": "drift",
            "reason": "merge wrote to files #810 changed after this PR branched",
            "unexpected": {"src/keel/cli.py": 810},
        }
        with contextlib.ExitStack() as stack:
            for p in self._merge_success_patches():
                stack.enter_context(p)
            stack.enter_context(patch("keel.cli._merge_drift_report", return_value=report))
            rc, out, _ = run(_merge_args(json_out=True))
            rc_human, out_human, _ = run(_merge_args())

        self.assertEqual(rc, 3)
        payload = json.loads(out)
        # The merge is still reported as having happened; only the verdict differs.
        self.assertTrue(payload["merged"])
        self.assertEqual(payload["reason"], "merged, but drift detected")
        self.assertEqual(payload["merge_verification"]["status"], "drift")
        # Human output must name the overtaking PR, not just say "drift".
        self.assertEqual(rc_human, 3)
        self.assertIn("810", out_human)

    def _gates_record(self, *, pr, head_sha, ok=True, blocked=False, error=None):
        return {
            "schema_version": ledger.LEDGER_SCHEMA_VERSION,
            "record_type": ledger.RECORD_TYPE_SHIP_RUN,
            "run_id": f"RUN-{pr}",
            "pull_request": {"number": pr},
            "git": {"head_sha": head_sha},
            "verdict": {"blocked": blocked},
            "gates": [{"gate": "build", "ok": ok, "skipped": False, "error": error}],
        }

    def _merge_with_gates(self, records):
        fake_report = _merge_capability_report()
        with (
            patch("keel.cli.runtime.detect", return_value=fake_report),
            patch("keel.cli.window.is_merge_open", return_value=True),
            patch(
                "keel.cli.github.pr_merge_snapshot",
                return_value=_json_result(
                    {
                        "headRefOid": "head-new",
                        "mergeStateStatus": "CLEAN",
                        "statusCheckRollup": [{"conclusion": "SUCCESS"}],
                    }
                ),
            ),
            patch(
                "keel.cli._verify_merge_evidence",
                return_value={
                    "head_sha": "head-new",
                    "enforced": True,
                    "verification": {"status": "pass", "missing": []},
                },
            ),
            patch("keel.cli.ledger.read_records", return_value=records),
            patch(
                "keel.cli._merge_drift_report",
                return_value={"status": "clean", "reason": "no overtaking merge"},
            ),
            patch("keel.cli.github.merge_pr", return_value=_proc("merged")),
        ):
            return run(_merge_args(json_out=True))

    def test_merge_requires_gates_pass_for_current_head(self):
        records = [self._gates_record(pr=123, head_sha="head-new")]
        rc, out, _ = self._merge_with_gates(records)

        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertTrue(data["merged"])
        self.assertTrue(data["gates_sha"]["matched"])
        self.assertEqual(data["gates_sha"]["head_sha"], "head-new")

    def test_merge_refuses_when_gates_pass_is_for_stale_head(self):
        records = [self._gates_record(pr=123, head_sha="head-old")]
        rc, out, _ = self._merge_with_gates(records)

        self.assertEqual(rc, 1)
        data = json.loads(out)
        self.assertFalse(data["merged"])
        self.assertFalse(data["gates_sha"]["matched"])
        self.assertIn("no gates-pass recorded for the current head head-new", data["reason"])

    def test_merge_refuses_when_no_gates_record_exists(self):
        rc, out, _ = self._merge_with_gates([])

        self.assertEqual(rc, 1)
        data = json.loads(out)
        self.assertIn("no gates-pass recorded for the current head head-new", data["reason"])

    def test_merge_refuses_when_gates_record_failed(self):
        records = [
            self._gates_record(pr=123, head_sha="head-new", ok=False, blocked=True),
        ]
        rc, out, _ = self._merge_with_gates(records)

        self.assertEqual(rc, 1)
        self.assertFalse(json.loads(out)["gates_sha"]["matched"])

    def test_merge_hotfix_bypasses_gates_sha_requirement(self):
        fake_report = _merge_capability_report()
        with (
            patch("keel.cli.runtime.detect", return_value=fake_report),
            patch(
                "keel.cli.github.pr_merge_snapshot",
                return_value=_json_result(
                    {
                        "headRefOid": "head-new",
                        "mergeStateStatus": "CLEAN",
                        "statusCheckRollup": [{"conclusion": "SUCCESS"}],
                    }
                ),
            ),
            patch(
                "keel.cli._verify_merge_evidence",
                return_value={
                    "head_sha": "head-new",
                    "enforced": True,
                    "verification": {"status": "pass", "missing": []},
                },
            ),
            patch("keel.cli.ledger.read_records") as read_mock,
            patch(
                "keel.cli._merge_drift_report",
                return_value={"status": "clean", "reason": "no overtaking merge"},
            ),
            patch("keel.cli.github.merge_pr", return_value=_proc("merged")),
            patch(
                "keel.cli.github.issue_facts",
                return_value=_proc(
                    json.dumps({"title": "boot loop", "labels": [{"name": "blocker"}]})
                ),
            ),
        ):
            argv = _merge_args(json_out=True)
            argv += ["--hotfix", "--blocker-rule", "blocker-label", "--issue", "42"]
            rc, out, _ = run(argv)

        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertTrue(data["merged"])
        self.assertTrue(data["gates_sha"]["bypassed"])
        self.assertEqual(data["gates_sha"]["reason"], "hotfix")
        self.assertEqual(data["hotfix_justification"]["kind"], "matched-rule")
        read_mock.assert_not_called()

    def test_the_hotfix_contract_lists_what_this_command_actually_bypasses(self):
        """Read the published contract's hotfix lists back off a real run (#1078).

        `ship.resolve_review_contract` published `hotfix_bypasses_window_only: True`
        beside the `--hotfix` path above, which also skips the gates-SHA requirement —
        so a consumer trusting the contract treated a hotfix merge as gates-verified
        when no gates-pass ledger record had ever been matched. Deriving the list from
        the merge record here is what stops the two halves drifting apart again: add a
        bypass to `_cmd_merge` without naming it in the contract and this fails.
        """
        fake_report = _merge_capability_report()
        with (
            patch("keel.cli.runtime.detect", return_value=fake_report),
            patch(
                "keel.cli.github.pr_merge_snapshot",
                return_value=_json_result(
                    {
                        "headRefOid": "head-new",
                        "mergeStateStatus": "CLEAN",
                        "statusCheckRollup": [{"conclusion": "SUCCESS"}],
                    }
                ),
            ),
            patch(
                "keel.cli._verify_merge_evidence",
                return_value={
                    "head_sha": "head-new",
                    "enforced": True,
                    "verification": {"status": "pass", "missing": []},
                },
            ),
            patch(
                "keel.cli.github.issue_facts",
                return_value=_proc(
                    json.dumps({"title": "boot loop", "labels": [{"name": "blocker"}]})
                ),
            ),
        ):
            argv = _merge_args(json_out=True, dry_run=True)
            argv += ["--hotfix", "--blocker-rule", "blocker-label", "--issue", "42"]
            rc, out, _ = run(argv)

        self.assertEqual(rc, 0)
        payload = json.loads(out)
        recorded_bypasses = sorted(
            key
            for key, value in payload.items()
            if isinstance(value, dict) and value.get("bypassed") is True
        )
        merge_gate = ship.resolve_review_contract(tier=3)["merge_gate"]
        self.assertEqual(merge_gate["hotfix_bypasses"], recorded_bypasses)
        # Everything the contract promises still runs is in the same record, present
        # and un-bypassed …
        for name in merge_gate["hotfix_never_bypasses"]:
            if name in payload:
                self.assertIsInstance(payload[name], dict)
                self.assertIsNot(payload[name].get("bypassed"), True, name)
        # … except `findings`, which blocks at the review verdict, before this command
        # is ever reached, and so has no key of its own here.
        self.assertEqual(set(merge_gate["hotfix_never_bypasses"]) - set(payload), {"findings"})

    def test_merge_reports_invalid_ledger_during_gates_check(self):
        fake_report = _merge_capability_report()
        with (
            patch("keel.cli.runtime.detect", return_value=fake_report),
            patch("keel.cli.window.is_merge_open", return_value=True),
            patch(
                "keel.cli.github.pr_merge_snapshot",
                return_value=_json_result(
                    {
                        "headRefOid": "head-new",
                        "mergeStateStatus": "CLEAN",
                        "statusCheckRollup": [{"conclusion": "SUCCESS"}],
                    }
                ),
            ),
            patch(
                "keel.cli._verify_merge_evidence",
                return_value={
                    "head_sha": "head-new",
                    "enforced": True,
                    "verification": {"status": "pass", "missing": []},
                },
            ),
            patch("keel.cli.ledger.read_records", side_effect=ledger.LedgerError("bad line")),
        ):
            rc, out, _ = run(_merge_args(json_out=True))

        self.assertEqual(rc, 1)
        self.assertIn("invalid run ledger", json.loads(out)["reason"])

    def test_merge_human_output_prints_gates_sha(self):
        args = Namespace(json=False, pr=7)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli._finish_merge(
                args, {"gates_sha": {"bypassed": False, "matched": True}}, "merged", code=0
            )
        self.assertIn("gates-sha: matched", out.getvalue())

        out_bypass = io.StringIO()
        with contextlib.redirect_stdout(out_bypass):
            cli._finish_merge(args, {"gates_sha": {"bypassed": True}}, "merged", code=0)
        self.assertIn("gates-sha: bypassed (hotfix)", out_bypass.getvalue())

        out_nomatch = io.StringIO()
        with contextlib.redirect_stdout(out_nomatch):
            cli._finish_merge(
                args, {"gates_sha": {"bypassed": False, "matched": False}}, "blocked", code=1
            )
        self.assertIn("gates-sha: no-match", out_nomatch.getvalue())

        out_just = io.StringIO()
        with contextlib.redirect_stdout(out_just):
            cli._finish_merge(
                args,
                {"hotfix_justification": {"kind": "matched-rule", "rule_id": "blocker-label"}},
                "merged",
                code=0,
            )
        self.assertIn("hotfix : matched-rule blocker-label", out_just.getvalue())

        out_override = io.StringIO()
        with contextlib.redirect_stdout(out_override):
            cli._finish_merge(
                args,
                {"hotfix_justification": {"kind": "operator-override", "operator": "tester"}},
                "merged",
                code=0,
            )
        self.assertIn("hotfix : operator-override tester", out_override.getvalue())

    def test_merge_human_output_prints_ci_and_evidence(self):
        args = Namespace(json=False, pr=7)
        payload = {
            "lock": {"status": "granted"},
            "ci": {"state": "pass"},
            "evidence": {"verification": {"status": "pass"}},
        }
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli._finish_merge(args, payload, "ok", code=0)

        self.assertEqual(rc, 0)
        self.assertIn("evidence: pass", out.getvalue())

    def test_merge_human_output_handles_sparse_payload(self):
        args = Namespace(json=False, pr=7)
        payload = {"lock": None, "ci": None, "evidence": {"verification": "bad"}}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli._finish_merge(args, payload, "blocked", code=1)

        self.assertEqual(rc, 1)
        self.assertIn("blocked", out.getvalue())

    def test_merge_snapshot_and_ci_rollup_edges(self):
        with patch(
            "keel.cli.github.pr_merge_snapshot",
            return_value=_proc("{"),
        ):
            with self.assertRaisesRegex(ValueError, "not JSON"):
                cli._merge_snapshot(1, cwd=".")
        pending = cli._ci_rollup_state(["bad", {"status": "PENDING"}])
        empty = cli._ci_rollup_state([])

        self.assertEqual(pending["state"], "pending")
        self.assertEqual(empty["reason"], "no-checks")

    def test_merge_ci_rollup_skipped_matches_ship_assessment(self):
        rollup = cli._ci_rollup_state([{"conclusion": "SKIPPED"}])

        self.assertTrue(ship.ci_passing("SKIPPED"))
        self.assertEqual(rollup["state"], "pass")

    def test_ci_rollup_state_ignores_superseded_failure_from_rerun(self):
        # Same check name reran to green; the stale FAILURE entry must not block.
        rollup = [
            {"name": "lint", "conclusion": "FAILURE", "completedAt": "2026-07-10T09:16:26Z"},
            {"name": "lint", "conclusion": "SUCCESS", "completedAt": "2026-07-10T09:17:35Z"},
        ]

        self.assertEqual(cli._ci_rollup_state(rollup)["state"], "pass")

    def test_ci_rollup_state_still_fails_on_current_failure(self):
        rollup = [
            {"name": "lint", "conclusion": "SUCCESS", "completedAt": "2026-07-10T09:16:26Z"},
            {"name": "lint", "conclusion": "FAILURE", "completedAt": "2026-07-10T09:17:35Z"},
        ]

        self.assertEqual(cli._ci_rollup_state(rollup)["state"], "fail")
        self.assertEqual(
            cli._ci_rollup_state(rollup)["check_completed_at"],
            {"lint": "2026-07-10T09:17:35Z"},
        )

    def test_ci_rollup_keeps_a_completion_time_only_when_it_is_a_stamp(self):
        ci = cli._ci_rollup_state(
            [
                {
                    "name": "keel evidence (verify)",
                    "conclusion": "FAILURE",
                    "completedAt": "2026-12-14T10:00:00Z",
                },
                {"name": "blank", "conclusion": "FAILURE", "completedAt": "  "},
                {"name": "missing", "conclusion": "FAILURE"},
                {"name": "weird", "conclusion": "ERROR", "completedAt": 5},
                {"name": "pending", "status": "IN_PROGRESS", "completedAt": "2026-12-14T10:00:00Z"},
            ]
        )
        self.assertEqual(
            ci["check_completed_at"],
            {"keel evidence (verify)": "2026-12-14T10:00:00Z"},
        )
        self.assertEqual(cli._ci_rollup_state([])["check_completed_at"], {})
        self.assertEqual(
            cli._ci_rollup_state([{"name": "ok", "conclusion": "SUCCESS"}])["check_completed_at"],
            {},
        )

    def test_dedupe_rollup_keys_by_context_and_skips_non_dicts(self):
        rollup = [
            "not-a-dict",
            {
                "context": "legacy-status",
                "conclusion": "FAILURE",
                "startedAt": "2026-07-10T09:00:00Z",
            },
            {
                "context": "legacy-status",
                "conclusion": "SUCCESS",
                "startedAt": "2026-07-10T09:05:00Z",
            },
            {"name": "unrelated-check", "conclusion": "SUCCESS"},
        ]

        deduped = cli._dedupe_rollup(rollup)

        by_key = {(item.get("context") or item.get("name")): item for item in deduped}
        self.assertEqual(len(deduped), 2)
        self.assertEqual(by_key["legacy-status"]["conclusion"], "SUCCESS")
        self.assertEqual(by_key["unrelated-check"]["conclusion"], "SUCCESS")

    def test_dedupe_rollup_keeps_latest_when_later_list_entry_is_older(self):
        # Rollup order is not guaranteed chronological; an out-of-order older
        # duplicate must not overwrite an already-newer entry for the same check.
        rollup = [
            {"name": "lint", "conclusion": "SUCCESS", "completedAt": "2026-07-10T09:17:35Z"},
            {"name": "lint", "conclusion": "FAILURE", "completedAt": "2026-07-10T09:16:26Z"},
        ]

        deduped = cli._dedupe_rollup(rollup)

        self.assertEqual(len(deduped), 1)
        self.assertEqual(deduped[0]["conclusion"], "SUCCESS")

    def test_dedupe_rollup_pending_requeue_beats_older_completed_entry(self):
        # A rerun freshly requeued has no conclusion/timestamp yet; it must not
        # lose to an older *completed* run of the same check just because it
        # lacks a timestamp — a new run can't be queued before the previous one
        # concluded, so "no conclusion yet" always outranks any concluded entry.
        rollup = [
            {"name": "lint", "conclusion": "SUCCESS", "completedAt": "2026-07-10T09:16:26Z"},
            {"name": "lint", "conclusion": None, "status": "QUEUED"},
        ]

        deduped = cli._dedupe_rollup(rollup)

        self.assertEqual(len(deduped), 1)
        self.assertIsNone(deduped[0]["conclusion"])
        self.assertEqual(cli._ci_rollup_state(rollup)["state"], "pending")

    def test_dedupe_rollup_pending_requeue_wins_regardless_of_list_order(self):
        rollup = [
            {"name": "lint", "conclusion": None, "status": "QUEUED"},
            {"name": "lint", "conclusion": "SUCCESS", "completedAt": "2026-07-10T09:16:26Z"},
        ]

        deduped = cli._dedupe_rollup(rollup)

        self.assertEqual(len(deduped), 1)
        self.assertIsNone(deduped[0]["conclusion"])

    def test_dedupe_rollup_unrecognized_pending_shape_does_not_mask_real_failure(self):
        # A no-conclusion entry only outranks a concluded one when its own
        # `status` is a recognized pending state — not merely because
        # `conclusion` is absent. A malformed/unexpected shape (no
        # conclusion, no recognized status) must fall back to timestamp
        # comparison so a genuine later FAILURE is never masked.
        rollup = [
            {"name": "flaky-check", "conclusion": None, "startedAt": "2026-07-01T09:00:00Z"},
            {"name": "flaky-check", "conclusion": "FAILURE", "completedAt": "2026-07-10T09:00:00Z"},
        ]

        deduped = cli._dedupe_rollup(rollup)

        self.assertEqual(len(deduped), 1)
        self.assertEqual(deduped[0]["conclusion"], "FAILURE")
        self.assertEqual(cli._ci_rollup_state(rollup)["state"], "fail")

    def test_verify_merge_evidence_uses_live_artifacts_and_tier(self):
        config = cli.cfg.load_config(PROJECTS / "keel.yaml")
        args = Namespace(
            pr=123,
            issue=265,
            root=str(REPO_ROOT),
            reviewers=1,
            review_comments="summary",
            jury=False,
            no_jury=True,
            jury_advisory=False,
            gate_label=None,
        )
        artifact = {
            "pr_body": "Closes #265",
            "pr_comments": [
                {
                    "body": "<!-- keel.review-verdict.v1 -->\nreviewer: a\n"
                    "vendor: claude\nhead: abc\nVerdict: LGTM"
                    "\n\nsrc/keel/cli.py: ok.",
                    "author_association": "OWNER",
                },
                {
                    "body": "<!-- keel.closure-comment.v1 -->",
                    "author_association": "OWNER",
                },
            ],
            "issue_comments": [
                {"body": "<!-- keel.closure-comment.v1 -->", "author_association": "OWNER"},
            ],
            "pr_reviews": [],
            "issue": 265,
            "head_sha": "abc",
            "changed_files": ["src/keel/cli.py"],
            "pr_labels": ["keel:ship", "agent:claude"],
        }
        with patch("keel.cli._load_evidence_artifacts", return_value=artifact):
            report = cli._verify_merge_evidence(args, config)

        self.assertTrue(report["enforced"])
        self.assertEqual(report["verification"]["status"], "pass")

    def test_verify_merge_evidence_does_not_require_post_merge_closure(self):
        config = cli.cfg.load_config(PROJECTS / "keel.yaml")
        args = Namespace(
            pr=123,
            issue=265,
            root=str(REPO_ROOT),
            reviewers=1,
            review_comments="summary",
            jury=False,
            no_jury=True,
            jury_advisory=False,
            gate_label=None,
            waiver_label=None,
        )
        artifact = {
            "pr_body": "Closes #265",
            "pr_comments": [
                {
                    "body": "<!-- keel.review-verdict.v1 -->\n"
                    "reviewer: a\nvendor: claude\nhead: abc\nVerdict: LGTM\n"
                    "Checked src/keel/cli.py _verify_merge_evidence and found no issues.",
                    "author_association": "OWNER",
                }
            ],
            "issue_comments": [],
            "pr_reviews": [],
            "issue": 265,
            "head_sha": "abc",
            "changed_files": ["src/keel/cli.py"],
            "pr_labels": ["keel:ship", "agent:claude"],
        }
        with patch("keel.cli._load_evidence_artifacts", return_value=artifact):
            report = cli._verify_merge_evidence(args, config)

        self.assertEqual(report["verification"]["phase"], "all")
        self.assertEqual(report["verification"]["status"], "waiting")
        self.assertIn("closure-comment-pr", report["verification"]["missing"])
        self.assertIn("closure-comment-issue", report["verification"]["missing"])

        with patch("keel.cli._load_evidence_artifacts", return_value=artifact):
            pre_merge_report = cli._verify_merge_evidence(
                args, config, phase=cli.evidence.PHASE_PRE_MERGE
            )

        self.assertEqual(pre_merge_report["verification"]["phase"], "pre-merge")
        self.assertEqual(pre_merge_report["verification"]["status"], "pass")
        self.assertEqual(pre_merge_report["verification"]["missing"], [])
        self.assertNotIn(
            "closure-comment-pr",
            [item["id"] for item in pre_merge_report["verification"]["results"]],
        )
        self.assertNotIn(
            "closure-comment-issue",
            [item["id"] for item in pre_merge_report["verification"]["results"]],
        )

    def test_capture_reconcile_plans_missing_marker_actions(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            rc, out, _ = run(
                [
                    "capture-reconcile",
                    config,
                    "--root",
                    d,
                    "--merged-pr",
                    "160",
                    "--linked-issue",
                    "160=42",
                    "--json",
                ]
            )

        self.assertEqual(rc, 0)
        data = json.loads(out)
        reconcile = data["reconcile"]
        self.assertEqual(data["contract"]["schema_version"], "keel.capture-reconcile.v1")
        self.assertTrue(data["no_mutations"])
        self.assertEqual(reconcile["status"], "actionable")
        self.assertEqual(
            reconcile["results"][0]["marker"], "compound-learning: pr=160 status=skipped:no-policy"
        )
        self.assertEqual(reconcile["results"][0]["actions"][-1]["type"], "close-linked-issue")

    def test_capture_reconcile_human_output_lists_dry_run_actions(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            rc, out, _ = run(
                [
                    "capture-reconcile",
                    config,
                    "--root",
                    d,
                    "--merged-pr",
                    "160",
                    "--linked-issue",
                    "160=42",
                ]
            )

        self.assertEqual(rc, 0)
        self.assertIn("DRY-RUN: emit-capture-marker", out)
        self.assertIn("close-linked-issue:issue-42:pr-160", out)

    def test_capture_reconcile_human_output_and_blocked_exit(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            path = Path(d) / "state" / "runs.jsonl"
            path.parent.mkdir(parents=True)
            path.write_text(
                '{"schema_version":"keel.run-ledger.v1","record_type":"ship_run",'
                '"pull_request":{"number":160},"capture":{"marker":"not a marker"}}\n',
                encoding="utf-8",
            )
            rc, out, _ = run(["capture-reconcile", config, "--root", d, "--merged-pr", "160"])

        self.assertEqual(rc, 1)
        self.assertIn("keel capture-reconcile", out)
        self.assertIn("PR #160  invalid", out)

    def test_capture_reconcile_reports_bad_mapping_and_reconcile_errors(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            with patch(
                "keel.cli.capture.reconcile_session",
                side_effect=cli.capture.CaptureError("bad reconcile"),
            ):
                rc_error, _, err_error = run(
                    [
                        "capture-reconcile",
                        config,
                        "--root",
                        d,
                        "--merged-pr",
                        "160",
                    ]
                )

        with self.assertRaisesRegex(cli.argparse.ArgumentTypeError, "linked issue mapping"):
            cli._parse_pr_issue_mapping("bad")
        with self.assertRaisesRegex(cli.argparse.ArgumentTypeError, "linked issue mapping"):
            cli._parse_pr_issue_mapping("160=0")
        self.assertEqual(rc_error, 1)
        self.assertIn("bad reconcile", err_error)

    def test_capture_reconcile_reports_config_and_ledger_errors(self):
        import tempfile

        rc_missing, _, err_missing = run(
            ["capture-reconcile", "/no/such.yaml", "--merged-pr", "160"]
        )
        self.assertEqual(rc_missing, 1)
        self.assertIn("no such config", err_missing)

        rc_invalid, _, err_invalid = run(
            ["capture-reconcile", _write_raw("extends: keel\n"), "--merged-pr", "160"]
        )
        self.assertEqual(rc_invalid, 1)
        self.assertIn("invalid keel config", err_invalid)

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            path = Path(d) / "state" / "runs.jsonl"
            path.parent.mkdir(parents=True)
            path.write_text("{", encoding="utf-8")
            rc_bad, _, err_bad = run(
                ["capture-reconcile", config, "--root", d, "--merged-pr", "160"]
            )

        self.assertEqual(rc_bad, 1)
        self.assertIn("invalid ledger", err_bad)

    def test_ledger_reports_missing_invalid_config_and_bad_file(self):
        import tempfile

        rc_missing, _, err_missing = run(["ledger", "/no/such.yaml"])
        self.assertEqual(rc_missing, 1)
        self.assertIn("no such config", err_missing)

        rc_invalid, _, err_invalid = run(["ledger", _write_raw("extends: keel\n")])
        self.assertEqual(rc_invalid, 1)
        self.assertIn("invalid keel config", err_invalid)

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_ledger("'true'")
            path = Path(d) / "state" / "runs.jsonl"
            path.parent.mkdir(parents=True)
            path.write_text("{", encoding="utf-8")
            rc_bad, _, err_bad = run(["ledger", config, "--root", d])
        self.assertEqual(rc_bad, 1)
        self.assertIn("invalid ledger", err_bad)

    def test_status_json_reads_checkpoint_and_ledger(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_state_paths("'true'")
            rc_checkpoint, _, _ = run(
                [
                    "checkpoint",
                    config,
                    "--root",
                    d,
                    "--write",
                    "--run-id",
                    "RUN-148",
                    "--checkpoint-command",
                    "overnight",
                    "--step",
                    "s6",
                    "--issue-queue",
                    "148",
                    "--issue-queue",
                    "146",
                    "--active-issue",
                    "148",
                    "--pull-request",
                    "168",
                    "--branch",
                    "feature/issue-148-progress-status",
                    "--worktree",
                    "worktrees/issue-148",
                ]
            )
            rc_ship, _, _ = run(
                [
                    "ship",
                    config,
                    "--root",
                    d,
                    "--live",
                    "--append-ledger",
                    "--issue",
                    "147",
                    "--pull-request",
                    "167",
                    "--capture-status",
                    "applied",
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                ]
            )
            rc, out, _ = run(["status", config, "--root", d, "--json"])

        self.assertEqual(rc_checkpoint, 0)
        self.assertEqual(rc_ship, 0)
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertEqual(payload["contract"]["schema_version"], "keel.progress-status.v1")
        self.assertEqual(payload["snapshot"]["status"], "waiting")
        self.assertEqual(payload["snapshot"]["current"]["wait_reason"], "ci")
        self.assertEqual(payload["snapshot"]["history"]["counts"]["shipped"], 1)
        self.assertEqual(payload["snapshot"]["capture_health"]["status"], "clean")
        self.assertEqual(payload["snapshot"]["next"]["issue"], 146)

    def test_status_human_output_no_active_run(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_state_paths("'true'")
            rc, out, _ = run(["status", config, "--root", d])

        self.assertEqual(rc, 0)
        self.assertIn("keel status", out)
        self.assertIn("no-active-run", out)
        self.assertIn("capture       : clean", out)
        self.assertIn("capture gaps  : 0", out)
        self.assertIn("orphans       : 0", out)
        self.assertIn("next          : -", out)

    def test_status_flags_live_branch_and_pr_orphans(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_state_paths("'true'")
            run(
                [
                    "checkpoint",
                    config,
                    "--root",
                    d,
                    "--write",
                    "--run-id",
                    "RUN-148",
                    "--checkpoint-command",
                    "overnight",
                    "--step",
                    "s6",
                    "--issue-queue",
                    "148",
                    "--active-issue",
                    "148",
                    "--pull-request",
                    "168",
                    "--branch",
                    "feature/issue-148",
                ]
            )
            rc, out, _ = run(
                [
                    "status",
                    config,
                    "--root",
                    d,
                    "--json",
                    "--live-branch",
                    "feature/issue-148",
                    "--live-branch",
                    "feature/orphan",
                    "--live-pr",
                    "168",
                    "--live-pr",
                    "999",
                ]
            )
        self.assertEqual(rc, 0)
        orphans = json.loads(out)["snapshot"]["orphans"]
        self.assertEqual(orphans["branches"], ["feature/orphan"])
        self.assertEqual(orphans["pull_requests"], [999])

    def test_status_human_output_renders_orphans(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_state_paths("'true'")
            rc, out, _ = run(
                [
                    "status",
                    config,
                    "--root",
                    d,
                    "--live-branch",
                    "feature/orphan",
                    "--live-pr",
                    "999",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertIn("orphans       : 2", out)
        self.assertIn("orphan branch : feature/orphan", out)
        self.assertIn("orphan pr     : #999", out)

    def test_status_reports_missing_invalid_config_checkpoint_and_ledger(self):
        import tempfile

        rc_missing, _, err_missing = run(["status", "/no/such.yaml"])
        self.assertEqual(rc_missing, 1)
        self.assertIn("no such config", err_missing)

        rc_invalid, _, err_invalid = run(["status", _write_raw("extends: keel\n")])
        self.assertEqual(rc_invalid, 1)
        self.assertIn("invalid keel config", err_invalid)

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_state_paths("'true'")
            checkpoint_path = Path(d) / "state" / "checkpoint.json"
            checkpoint_path.parent.mkdir(parents=True)
            checkpoint_path.write_text("{", encoding="utf-8")
            rc_bad_checkpoint, _, err_bad_checkpoint = run(["status", config, "--root", d])

        self.assertEqual(rc_bad_checkpoint, 1)
        self.assertIn("invalid checkpoint", err_bad_checkpoint)

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_state_paths("'true'")
            ledger_path = Path(d) / "state" / "runs.jsonl"
            ledger_path.parent.mkdir(parents=True)
            ledger_path.write_text("{", encoding="utf-8")
            rc_bad_ledger, _, err_bad_ledger = run(["status", config, "--root", d])

        self.assertEqual(rc_bad_ledger, 1)
        self.assertIn("invalid ledger", err_bad_ledger)

    def test_checkpoint_write_read_and_resume_json(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_checkpoint("'true'")
            rc, out, _ = run(
                [
                    "checkpoint",
                    config,
                    "--root",
                    d,
                    "--write",
                    "--json",
                    "--run-id",
                    "RUN-149",
                    "--checkpoint-command",
                    "ship",
                    "--step",
                    "s6",
                    "--target",
                    "issue #149",
                    "--issue-queue",
                    "149",
                    "--active-issue",
                    "149",
                    "--branch",
                    "feat/issue-149-resume",
                    "--worktree",
                    "worktrees/issue-149",
                    "--pull-request",
                    "170",
                    "--head-sha",
                    "abc123",
                    "--completed-step",
                    "s0",
                    "--completed-step",
                    "s1",
                    "--last-check",
                    "ci",
                    "--jury-mode",
                    "gating",
                    "--stop-reason",
                    "waiting on CI",
                ]
            )
            checkpoint_path = Path(d) / "state" / "checkpoint.json"
            rc_read, out_read, _ = run(["checkpoint", config, "--root", d, "--json"])
            rc_resume, out_resume, _ = run(
                [
                    "resume",
                    config,
                    "--root",
                    d,
                    "--json",
                    "--live-pr-state",
                    "open",
                    "--live-worktree-state",
                    "present",
                ]
            )

        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["path"], str(checkpoint_path.resolve()))
        self.assertEqual(data["checkpoint"]["position"]["current_step"], "s6")
        self.assertEqual(data["checkpoint"]["resume"]["action"], "recheck-ci")
        self.assertEqual(rc_read, 0)
        read = json.loads(out_read)
        self.assertEqual(read["status"], "present")
        self.assertEqual(read["checkpoint"]["run_id"], "RUN-149")
        self.assertEqual(read["checkpoint"]["state"]["jury_mode"], "gating")
        self.assertEqual(rc_resume, 0)
        plan = json.loads(out_resume)["resume_plan"]
        self.assertEqual(plan["status"], "waiting-on-ci")
        self.assertEqual(plan["next_step"], "s6")
        self.assertEqual(plan["resume_action"], "recheck-ci")

    def test_resume_after_merge_before_capture(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_checkpoint("'true'")
            rc_write, _, _ = run(
                [
                    "checkpoint",
                    config,
                    "--root",
                    d,
                    "--write",
                    "--run-id",
                    "RUN-149",
                    "--step",
                    "s10",
                    "--pull-request",
                    "170",
                    "--merge-state",
                    "merged",
                    "--capture-state",
                    "not-started",
                    "--close-state",
                    "not-started",
                ]
            )
            rc, out, _ = run(
                [
                    "resume",
                    config,
                    "--root",
                    d,
                    "--json",
                    "--live-pr-state",
                    "merged",
                ]
            )

        self.assertEqual(rc_write, 0)
        self.assertEqual(rc, 0)
        plan = json.loads(out)["resume_plan"]
        self.assertEqual(plan["status"], "needs-capture")
        self.assertEqual(plan["next_step"], "s11")
        self.assertEqual(plan["resume_action"], "run-or-verify-capture")

    def test_resume_after_merge_ignores_missing_worktree(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_checkpoint("'true'")
            rc_write, _, _ = run(
                [
                    "checkpoint",
                    config,
                    "--root",
                    d,
                    "--write",
                    "--run-id",
                    "RUN-149",
                    "--step",
                    "s10",
                    "--worktree",
                    "worktrees/issue-149",
                    "--pull-request",
                    "170",
                    "--merge-state",
                    "merged",
                ]
            )
            rc, out, _ = run(
                [
                    "resume",
                    config,
                    "--root",
                    d,
                    "--json",
                    "--live-pr-state",
                    "merged",
                    "--live-worktree-state",
                    "missing",
                ]
            )

        self.assertEqual(rc_write, 0)
        self.assertEqual(rc, 0)
        plan = json.loads(out)["resume_plan"]
        self.assertEqual(plan["status"], "needs-capture")
        self.assertEqual(plan["next_step"], "s11")

    def test_resume_ambiguous_live_state_returns_one(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_checkpoint("'true'")
            rc_write, _, _ = run(
                [
                    "checkpoint",
                    config,
                    "--root",
                    d,
                    "--write",
                    "--run-id",
                    "RUN-149",
                    "--step",
                    "s7",
                    "--worktree",
                    "worktrees/issue-149",
                    "--pull-request",
                    "170",
                ]
            )
            rc, out, _ = run(
                [
                    "resume",
                    config,
                    "--root",
                    d,
                    "--json",
                    "--live-worktree-state",
                    "missing",
                ]
            )

        self.assertEqual(rc_write, 0)
        self.assertEqual(rc, 1)
        plan = json.loads(out)["resume_plan"]
        self.assertEqual(plan["status"], "ambiguous")
        self.assertFalse(plan["can_resume"])
        self.assertTrue(plan["warnings"])

    def test_resume_closed_unmerged_pr_returns_one(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_checkpoint("'true'")
            rc_write, _, _ = run(
                [
                    "checkpoint",
                    config,
                    "--root",
                    d,
                    "--write",
                    "--run-id",
                    "RUN-149",
                    "--step",
                    "s7",
                    "--pull-request",
                    "170",
                ]
            )
            rc, out, _ = run(
                [
                    "resume",
                    config,
                    "--root",
                    d,
                    "--json",
                    "--live-pr-state",
                    "closed",
                ]
            )

        self.assertEqual(rc_write, 0)
        self.assertEqual(rc, 1)
        plan = json.loads(out)["resume_plan"]
        self.assertEqual(plan["status"], "ambiguous")
        self.assertIn("closed", plan["reason"])

    def test_checkpoint_human_missing_present_and_resume_output(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_checkpoint("'true'")
            rc_missing, out_missing, _ = run(["checkpoint", config, "--root", d])
            rc_resume_missing, out_resume_missing, _ = run(["resume", config, "--root", d])
            rc_write, _, _ = run(
                [
                    "checkpoint",
                    config,
                    "--root",
                    d,
                    "--write",
                    "--run-id",
                    "RUN-149",
                    "--step",
                    "s2",
                ]
            )
            rc_present, out_present, _ = run(["checkpoint", config, "--root", d])
            rc_resume, out_resume, _ = run(["resume", config, "--root", d])

        self.assertEqual(rc_missing, 0)
        self.assertIn("missing", out_missing)
        self.assertEqual(rc_resume_missing, 0)
        self.assertIn("no-checkpoint", out_resume_missing)
        self.assertEqual(rc_write, 0)
        self.assertEqual(rc_present, 0)
        self.assertIn("RUN-149", out_present)
        self.assertIn("safe boundary", out_present)
        self.assertEqual(rc_resume, 0)
        self.assertIn("ready", out_resume)
        self.assertIn("ensure-branch-and-worktree", out_resume)

    def test_checkpoint_reports_missing_invalid_config_and_bad_file(self):
        import tempfile

        rc_missing, _, err_missing = run(["checkpoint", "/no/such.yaml"])
        self.assertEqual(rc_missing, 1)
        self.assertIn("no such config", err_missing)

        rc_checkpoint_invalid, _, err_checkpoint_invalid = run(
            ["checkpoint", _write_raw("extends: keel\n")]
        )
        self.assertEqual(rc_checkpoint_invalid, 1)
        self.assertIn("invalid keel config", err_checkpoint_invalid)

        rc_resume_missing, _, err_resume_missing = run(["resume", "/no/such.yaml"])
        self.assertEqual(rc_resume_missing, 1)
        self.assertIn("no such config", err_resume_missing)

        rc_invalid, _, err_invalid = run(["resume", _write_raw("extends: keel\n")])
        self.assertEqual(rc_invalid, 1)
        self.assertIn("invalid keel config", err_invalid)

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_checkpoint("'true'")
            path = Path(d) / "state" / "checkpoint.json"
            path.parent.mkdir(parents=True)
            path.write_text("{", encoding="utf-8")
            rc_bad_checkpoint, _, err_bad_checkpoint = run(["checkpoint", config, "--root", d])
            rc_bad_resume, _, err_bad_resume = run(["resume", config, "--root", d])
            with patch(
                "keel.cli.checkpoint.build_checkpoint_record",
                side_effect=cli.checkpoint.CheckpointError("cannot checkpoint"),
            ):
                rc_bad_write, _, err_bad_write = run(
                    [
                        "checkpoint",
                        config,
                        "--root",
                        d,
                        "--write",
                        "--run-id",
                        "RUN-149",
                        "--step",
                        "s0",
                    ]
                )

        self.assertEqual(rc_bad_checkpoint, 1)
        self.assertIn("invalid checkpoint", err_bad_checkpoint)
        self.assertEqual(rc_bad_resume, 1)
        self.assertIn("invalid checkpoint", err_bad_resume)
        self.assertEqual(rc_bad_write, 1)
        self.assertIn("cannot checkpoint", err_bad_write)

    def test_resume_human_ambiguous_prints_warning(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            config = _write_config_with_checkpoint("'true'")
            rc_write, _, _ = run(
                [
                    "checkpoint",
                    config,
                    "--root",
                    d,
                    "--write",
                    "--run-id",
                    "RUN-149",
                    "--step",
                    "s7",
                    "--worktree",
                    "worktrees/issue-149",
                ]
            )
            rc, out, _ = run(
                [
                    "resume",
                    config,
                    "--root",
                    d,
                    "--live-worktree-state",
                    "missing",
                ]
            )

        self.assertEqual(rc_write, 0)
        self.assertEqual(rc, 1)
        self.assertIn("ambiguous", out)
        self.assertIn("warning", out)

    def test_ship_human_append_ledger_dry_run_message(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(
                ["ship", _write_config_with_ledger("'true'"), "--root", d, "--append-ledger"]
            )
        self.assertEqual(rc, 0)
        self.assertIn("run ledger", out)
        self.assertIn("ledger append : dry-run/no-live", out)

    def test_ship_live_json_allows_ready_issue_after_consent(self):
        import tempfile

        body = (
            "## Problem\nAgents need issue readiness.\n\n"
            "## Deliverable\nExpose intake status.\n\n"
            "## Acceptance criteria\n"
            "- Live preflight continues for ready issues.\n"
        )
        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(
                [
                    "ship",
                    _write_config("'true'"),
                    "--root",
                    d,
                    "--live",
                    "--json",
                    "--issue-title",
                    "Add intake",
                    "--issue-body",
                    body,
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                ]
            )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["contract"]["issue_intake"]["status"], "ready")
        self.assertIn("result", data)

    def test_failing_gate_blocks(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(["ship", _write_config("'false'"), "--root", d])
        self.assertEqual(rc, 1)
        self.assertIn("BLOCK", out)

    def test_missing_config(self):
        rc, _, err = run(["ship", "/no/such.yaml"])
        self.assertEqual(rc, 1)
        self.assertIn("no such config", err)

    def test_invalid_config(self):
        rc, _, err = run(["ship", _write_raw("extends: keel\n")])
        self.assertEqual(rc, 1)
        self.assertIn("invalid keel config", err)

    def test_bogus_gate_errors(self):
        p = _write_raw(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
            "repo: x\ngates: [bogus]\nknobs:\n  build_gate_cmd: 'true'\n"
        )
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, _, err = run(["ship", p, "--root", d])
        self.assertEqual(rc, 1)
        self.assertTrue(err)

    def test_missing_required_capability_blocks_before_ship(self):
        p = _write_raw(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\nrepo: x\n"
            "gates: [build]\nknobs:\n  build_gate_cmd: 'true'\n"
            "  required_capabilities: [release-publish]\n"
        )
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, _, err = run(["ship", p, "--root", d])
        self.assertEqual(rc, 1)
        self.assertIn("missing required", err)

    def test_pr_ci_requires_transport_check_runs(self):
        import tempfile

        fake_report = runtime.CapabilityReport(
            (
                runtime.Capability("shell", True, "ok", "test"),
                runtime.Capability("git", True, "ok", "test"),
                runtime.Capability("worktree", True, "ok", "test"),
                runtime.Capability("gh", False, "missing", "test"),
                runtime.Capability("gh-auth", False, "missing", "test"),
                runtime.Capability("github-mcp", False, "missing", "test"),
            )
        )
        with (
            tempfile.TemporaryDirectory() as d,
            patch("keel.cli.runtime.detect", return_value=fake_report),
        ):
            rc, _, err = run(["ship", _write_config("'true'"), "--root", d, "--pr", "7"])
        self.assertEqual(rc, 1)
        self.assertIn("missing required GitHub transport capability: check_runs", err)

    def test_unloadable_extension_warned(self):
        import tempfile

        p = _write_raw(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\nrepo: x\n"
            "gates: [build]\nknobs:\n  build_gate_cmd: 'true'\n"
            "extensions:\n  tester: [missing.md]\nextensions_dir: .keel/extensions\n"
        )
        with tempfile.TemporaryDirectory() as d:
            rc, _, err = run(["ship", p, "--root", d])
        self.assertEqual(rc, 0)
        self.assertIn("extension not loaded", err)


class TestSingleVendorBenchCanLandATierThreeChange(unittest.TestCase):
    """The #1065 acceptance criteria, driven through the merge gate that refused it.

    A project whose reviewers all come from one vendor — the normal case for someone
    with one agent CLI installed — must be able to land a TIER-3 change without naming
    `evidence_require_distinct_vendors` anywhere, and must still be refused, with the
    same message, once it sets the knob to true.
    """

    #: Three genuinely separate reviewers that happen to share a vendor: the shape the
    #: 1.20.0 tier-derived default turned into an unmergeable pull request.
    SAME_VENDOR_VERDICTS = tuple(
        f"keel.review-verdict.v1\nreviewer: {who}\nvendor: anthropic\nhead: abc\nVerdict: LGTM"
        f"\n\nsrc/acme/auth.py: checked the token refresh path; ok."
        for who in ("lead", "gate", "third")
    )

    def _verify(self, knob_line=""):
        config = _write_raw(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
            "repo: acme/example\ngates: [build]\nknobs:\n  build_gate_cmd: 'true'\n"
            "  tier3_globs: ['src/acme/auth.py']\n" + knob_line
        )
        args = Namespace(
            path=config,
            root=str(REPO_ROOT),
            pr=300,
            reviewers=None,
            review_comments="inline",
            jury=False,
            no_jury=True,
            jury_advisory=False,
            jury_vendors=None,
            require_distinct_vendors=False,
            gate_label=None,
            waiver_label=None,
            deferral=[],
            phase="pre-merge",
            require_armed=False,
            dry_run=False,
            issue=None,
        )
        artifacts = {
            "pr_body": "Closes #1",
            "pr_comments": [
                _trusted_comment("<!-- keel.closure-comment.v1 -->"),
                *(_trusted_comment(body) for body in self.SAME_VENDOR_VERDICTS),
            ],
            "issue_comments": [_trusted_comment("<!-- keel.closure-comment.v1 -->")],
            "pr_reviews": [],
            "issue": 1,
            "head_sha": "abc",
            "head_ref": "feature/x",
            # Matches `tier3_globs`, so the change really does classify TIER-3 — the tier
            # the old default made unreachable for this bench.
            "changed_files": ["src/acme/auth.py"],
            "pr_labels": ["keel:ship", "agent:claude"],
        }
        with patch("keel.cli._load_evidence_artifacts", return_value=artifacts):
            return cli._verify_merge_evidence(args, cli.cfg.load_config(config))

    def _distinctness_findings(self, payload):
        return [
            f
            for f in payload["verification"]["findings"]
            if f["id"] == "review-vendor-distinctness"
        ]

    def test_the_unset_knob_lets_a_one_vendor_bench_merge_at_tier_three(self):
        payload = self._verify()

        self.assertTrue(payload["enforced"])
        # Three required review verdicts is `reviewer_count(3)`: the gate really did
        # resolve TIER-3 rather than passing on a softer tier.
        self.assertEqual(
            [r["id"] for r in payload["verification"]["results"] if r["kind"] == "review"],
            ["review-verdict-1", "review-verdict-2", "review-verdict-3"],
        )
        self.assertEqual(payload["verification"]["missing"], [])
        self.assertEqual(self._distinctness_findings(payload), [])
        self.assertEqual(payload["verification"]["status"], "pass")

    def test_setting_it_true_still_refuses_with_the_same_message(self):
        payload = self._verify("  evidence_require_distinct_vendors: true\n")

        self.assertEqual(payload["verification"]["missing"], [])
        self.assertEqual(payload["verification"]["status"], "fail")
        self.assertEqual(
            [f["message"] for f in self._distinctness_findings(payload)],
            ["require_distinct_vendors: review verdicts share a vendor: anthropic."],
        )


class TestShipEarlyAttribution(unittest.TestCase):
    """`keel ship --pr N` checks the attribution labels before CI is awaited (#1504)."""

    GH_UP = runtime.CapabilityReport(
        (
            runtime.Capability("shell", True, "ok", "test"),
            runtime.Capability("git", True, "ok", "test"),
            runtime.Capability("worktree", True, "ok", "test"),
            runtime.Capability("gh", True, "ok", "test"),
            runtime.Capability("gh-auth", True, "ok", "test"),
            runtime.Capability("github-mcp", False, "missing", "test"),
        )
    )
    LIVE = ["--live", "--approve-scope", "filesystem,git,github", "--operator", "tester"]

    GATED = "keel:ship"

    def _ship(
        self,
        labels,
        *extra,
        implementer=None,
        head_ref="main",
        head_sha=None,
        title="",
        comments=None,
        reviews=None,
        record=None,
        owner="acme/widget",
        list_error=None,
        pr_error=None,
    ):
        import tempfile

        argv = ["--implementer", implementer] if implementer else []
        self.requests = []

        def gh_list(args, *, cwd):
            self.requests.append("/".join(args))
            if list_error is not None:
                raise list_error
            return (reviews if args[-1] == "reviews" else comments) or []

        def gh_json(args, *, cwd):
            self.requests.append("/".join(args))
            if pr_error is not None:
                raise pr_error
            head = {"ref": head_ref}
            if head_sha:
                head["sha"] = head_sha
            payload = {"head": head}
            if title:
                payload["title"] = title
            return payload

        with (
            tempfile.TemporaryDirectory() as d,
            patch("keel.cli.runtime.detect", return_value=self.GH_UP),
            patch("keel.cli.github.pr_labels", return_value=labels),
            patch("keel.cli.github.pr_head_ref_oid", return_value="abc123"),
            patch("keel.cli.github.ci_conclusion", return_value="SUCCESS"),
            patch("keel.cli.github.ci_check_names", return_value=["CI"]),
            patch("keel.cli.github.ci_workflow_names", return_value=None),
            # The checkout is on a keel-shaped branch whatever the PR is: it must not count.
            patch("keel.cli.git.current_branch", return_value="fix/issue-7-checkout"),
            patch("keel.cli.git.rev_parse", return_value="abc123"),
            patch("keel.cli.git.changed_files", return_value=[]),
            patch("keel.cli.git.diff", return_value=""),
            patch("keel.cli._gh_json_list", side_effect=gh_list),
            patch("keel.cli._gh_json", side_effect=gh_json),
            patch("keel.cli._merge_ledger_record", return_value=record),
            patch(
                "keel.cli._owner_repo",
                side_effect=(lambda _c: owner) if owner else ValueError("no owner"),
            ),
        ):
            return run(["ship", _write_config("'true'"), "--root", d, "--pr", "7", *argv, *extra])

    def test_live_refuses_without_an_agent_label_and_names_the_fix(self):
        rc, _, err = self._ship([self.GATED], *self.LIVE)
        self.assertEqual(rc, 1)
        self.assertIn("missing a mandatory agent:<vendor>", err)
        line = "gh pr edit 7 --add-label 'agent:<vendor>' --add-label 'model:<base>'"
        self.assertIn(line, err)

    def test_the_printed_fix_command_parses_as_a_shell_line(self):
        import shlex

        _, _, err = self._ship([self.GATED], *self.LIVE)
        fix = err.split("Fix: ", 1)[1].splitlines()[0]
        self.assertEqual(
            shlex.split(fix),
            [
                "gh",
                "pr",
                "edit",
                "7",
                "--add-label",
                "agent:<vendor>",
                "--add-label",
                "model:<base>",
            ],
        )

    def test_fix_command_uses_the_implementers_real_labels(self):
        rc, _, err = self._ship([self.GATED], *self.LIVE, implementer="claude:opus")
        self.assertEqual(rc, 1)
        self.assertIn("gh pr edit 7 --add-label agent:claude --add-label model:opus", err)

    def test_live_json_refusal_is_an_error_payload(self):
        rc, out, _ = self._ship([self.GATED], *self.LIVE, "--json")
        self.assertEqual(rc, 1)
        self.assertIn("gh pr edit 7", json.loads(out)["error"])

    def test_an_ungoverned_pr_is_not_refused_on_live(self):
        rc, _, err = self._ship(["bug"], *self.LIVE)
        self.assertEqual(rc, 0)
        self.assertNotIn("attribution", err)

    def test_the_prs_own_head_arms_the_check(self):
        rc, _, err = self._ship(["bug"], *self.LIVE, head_ref="fix/issue-7-x")
        self.assertEqual(rc, 1)
        self.assertIn("missing a mandatory agent:<vendor>", err)

    def test_the_checkout_branch_never_arms_the_check(self):
        # The checkout is `fix/issue-7-checkout` (see `_ship`); the PR's head is not keel's.
        rc, _, err = self._ship(["bug"], *self.LIVE, head_ref="feature/other")
        self.assertEqual(rc, 0)
        self.assertNotIn("attribution", err)

    def test_a_provenance_comment_arms_the_check_and_comments_are_requested(self):
        comment = {"body": "keel.ship-provenance.v1\n", "author_association": "OWNER"}
        rc, _, err = self._ship(["bug"], *self.LIVE, comments=[comment])
        self.assertEqual(rc, 1)
        self.assertIn("missing a mandatory agent:<vendor>", err)
        self.assertIn("repos/acme/widget/issues/7/comments", self.requests)
        self.assertIn("repos/acme/widget/pulls/7/reviews", self.requests)
        self.assertIn("repos/acme/widget/pulls/7", self.requests)

    def test_a_review_verdict_on_the_pr_arms_the_check(self):
        review = {"body": "keel.review-verdict.v1\nVerdict: LGTM\n", "author_association": "OWNER"}
        rc, _, err = self._ship(["bug"], *self.LIVE, reviews=[review])
        self.assertEqual(rc, 1)
        self.assertIn("missing a mandatory agent:<vendor>", err)

    def test_the_ledger_implementer_supplies_the_real_labels(self):
        record = {"type": "ship_run", "pr": 7, "actors": {"implementer": "codex:gpt-5"}}
        rc, _, err = self._ship([self.GATED], *self.LIVE, record=record)
        self.assertEqual(rc, 1)
        self.assertIn("gh pr edit 7 --add-label agent:codex --add-label model:gpt-5", err)

    def test_the_implementer_flag_wins_over_the_ledger(self):
        record = {"type": "ship_run", "pr": 7, "actors": {"implementer": "codex:gpt-5"}}
        _, _, err = self._ship([self.GATED], *self.LIVE, implementer="claude:opus", record=record)
        self.assertIn("--add-label agent:claude --add-label model:opus", err)

    def test_failing_context_reads_never_abort_a_ship_with_both_labels(self):
        for kwargs in (
            {"list_error": ValueError("gh failed")},
            {"list_error": RuntimeError("boom")},
            {"pr_error": OSError("no gh")},
            {"owner": None},
        ):
            with self.subTest(**{k: type(v).__name__ for k, v in kwargs.items()}):
                rc, _, err = self._ship(
                    [self.GATED, "agent:claude", "model:opus"], *self.LIVE, **kwargs
                )
                self.assertEqual(rc, 0)
                self.assertNotIn("attribution", err)

    def test_unreadable_context_arms_nothing_but_the_labels_still_do(self):
        rc, _, _ = self._ship(["bug"], *self.LIVE, list_error=RuntimeError("boom"))
        self.assertEqual(rc, 0)
        rc, _, err = self._ship([self.GATED], *self.LIVE, list_error=RuntimeError("boom"))
        self.assertEqual(rc, 1)

    def test_ship_and_review_reach_the_same_governed_decision_for_one_pr(self):
        import tempfile

        comment = {"body": "keel.ship-provenance.v1\n", "author_association": "OWNER"}
        fixtures = (
            ("bug", [], [], "feature/other"),
            ("bug", [], [], "fix/issue-7-x"),
            ("bug", [comment], [], "feature/other"),
            ("keel:ship", [], [], "feature/other"),
            ("keel:evidence-waived", [comment], [], "fix/issue-7-x"),
        )
        with tempfile.TemporaryDirectory() as d:
            config = cli.cfg.load_config(_write_config("'true'"))
            args = Namespace(pr=7, root=d)
            for label, comments, reviews, head_ref in fixtures:
                labels = [label]
                ctx = {
                    "pr_labels": labels,
                    "head_ref": head_ref,
                    "pr_comments": comments,
                    "pr_reviews": reviews,
                }
                pulls = {"head": {"ref": head_ref}}
                with (
                    self.subTest(label=label, head_ref=head_ref, comments=len(comments)),
                    patch("keel.cli._owner_repo", return_value="acme/widget"),
                    patch("keel.cli._gh_json", return_value=pulls),
                    patch(
                        "keel.cli._gh_json_list",
                        side_effect=lambda a, *, cwd, r=reviews, c=comments: (
                            r if a[-1] == "reviews" else c
                        ),
                    ),
                ):
                    reviewed = cli._review_attribution_problem(args, config, ctx) is not None
                    shipped, _, _ = cli._ship_pr_governance(args, config, labels)
                    self.assertEqual(reviewed, shipped)

    def test_dry_run_reports_but_does_not_fail(self):
        rc, _, err = self._ship([self.GATED])
        self.assertEqual(rc, 0)
        self.assertIn("warning: PR #7 attribution:", err)
        self.assertIn("gh pr edit 7", err)

    def test_dry_run_with_only_the_model_label_missing_warns(self):
        rc, _, err = self._ship([self.GATED, "agent:claude"])
        self.assertEqual(rc, 0)
        self.assertIn("warning: PR #7 attribution: PR has no model:<base>", err)
        self.assertNotIn("dry-run:", err)

    def test_missing_model_label_only_warns_on_live(self):
        rc, _, err = self._ship([self.GATED, "agent:claude"], *self.LIVE)
        self.assertEqual(rc, 0)
        self.assertIn("warning: PR #7 attribution: PR has no model:<base>", err)
        self.assertIn("gh pr edit 7 --add-label 'model:<base>'", err)
        self.assertNotIn("--add-label 'agent:", err)

    def test_complete_labels_are_silent(self):
        rc, _, err = self._ship([self.GATED, "agent:claude", "model:opus"], *self.LIVE)
        self.assertEqual(rc, 0)
        self.assertNotIn("attribution", err)

    def test_unreadable_labels_do_not_refuse(self):
        rc, _, err = self._ship(None, *self.LIVE)
        self.assertEqual(rc, 0)
        self.assertNotIn("attribution", err)

    def test_the_waiver_label_skips_the_check(self):
        rc, _, err = self._ship([self.GATED, "keel:evidence-waived"], *self.LIVE)
        self.assertEqual(rc, 0)
        self.assertNotIn("attribution", err)

    def test_a_blocking_insubstantial_verdict_is_reported_before_the_gates(self):
        thin = {
            "body": "keel.review-verdict.v1\nreviewer: alice\nhead: abc123\n\nVerdict: LGTM\n",
            "author_association": "OWNER",
            "created_at": "2026-10-01T10:00:00Z",
        }
        labels = [self.GATED, "agent:claude", "model:opus"]
        rc, _, err = self._ship(
            labels, *self.LIVE, comments=[thin], head_sha="abc123", title="Fix the gate"
        )
        self.assertEqual(rc, 1)
        self.assertIn("review-verdict-insubstantial", err)
        self.assertIn("alice", err)
        self.assertIn("concrete verdict", err)

    def test_a_blocking_insubstantial_verdict_is_an_error_payload(self):
        thin = {
            "body": "keel.review-verdict.v1\nreviewer: alice\nhead: abc123\n\nVerdict: LGTM\n",
            "author_association": "OWNER",
        }
        labels = [self.GATED, "agent:claude", "model:opus"]
        rc, out, _ = self._ship(labels, *self.LIVE, "--json", comments=[thin], head_sha="abc123")
        self.assertEqual(rc, 1)
        self.assertIn("review-verdict-insubstantial", json.loads(out)["error"])

    def test_a_dry_run_warns_about_a_blocking_insubstantial_verdict(self):
        thin = {
            "body": "keel.review-verdict.v1\nreviewer: alice\nhead: abc123\n\nVerdict: LGTM\n",
            "author_association": "OWNER",
        }
        labels = [self.GATED, "agent:claude", "model:opus"]
        rc, _, err = self._ship(labels, comments=[thin], head_sha="abc123")
        self.assertEqual(rc, 0)
        self.assertIn("warning: review-verdict-insubstantial:", err)

    def test_an_insubstantial_verdict_on_an_older_head_does_not_refuse_ship(self):
        thin = {
            "body": "keel.review-verdict.v1\nreviewer: alice\nhead: oldsha\n\nVerdict: LGTM\n",
            "author_association": "OWNER",
            "created_at": "2026-10-01T10:00:00Z",
        }
        concrete = {
            "body": (
                "keel.review-verdict.v1\nreviewer: bob\nhead: abc123\n\n"
                "Verdict: LGTM\n\nChecked `src/keel/evidence.py`.\n"
            ),
            "author_association": "OWNER",
            "created_at": "2026-10-01T11:00:00Z",
        }
        labels = [self.GATED, "agent:claude", "model:opus"]
        rc, _, err = self._ship(labels, *self.LIVE, comments=[thin, concrete], head_sha="abc123")
        self.assertEqual(rc, 0)
        self.assertNotIn("review-verdict-insubstantial", err)


class TestInsubstantialEarlyCheckEdges(unittest.TestCase):
    """Branches of the pre-merge substance check that a live PR does not hit."""

    def test_a_minor_finding_and_a_blank_message_do_not_become_a_refusal(self):
        self.assertIsNone(
            cli._insubstantial_refusal([{"severity": "minor", "message": "x"}], posting=True)
        )
        text = cli._insubstantial_refusal([{"severity": "major"}], posting=False)
        self.assertIn("review-verdict-insubstantial:", text)

    def test_missing_comment_lists_are_read_as_empty(self):
        items = cli._review_context_items({}, ["keel.review-verdict.v1\n"])
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["author_association"], "OWNER")
        self.assertEqual(items[0]["created_at"], cli._PENDING_VERDICT_AT)

    def test_an_edited_comment_keeps_its_created_at(self):
        from keel.review import PostTarget

        post = PostTarget(
            artifact="review-verdict",
            target_kind="pr",
            target_number=1,
            run_id="run:rv-a",
            marker="keel.review-verdict.v1",
            body="new",
        )
        matched = {
            "body": "keel.review-verdict.v1\n<!-- keel.run-id: run:rv-a -->\n",
            "created_at": "2026-10-01T10:00:00Z",
        }
        self.assertEqual(cli._pending_verdict_created_at("nope", post), cli._PENDING_VERDICT_AT)
        self.assertEqual(
            cli._pending_verdict_created_at(["not-a-comment"], post), cli._PENDING_VERDICT_AT
        )
        self.assertEqual(cli._pending_verdict_created_at([], post), cli._PENDING_VERDICT_AT)
        self.assertEqual(
            cli._pending_verdict_created_at(["not-a-comment", matched], post),
            "2026-10-01T10:00:00Z",
        )
        self.assertEqual(
            cli._pending_verdict_created_at(
                [
                    {**matched, "created_at": ""},
                ],
                post,
            ),
            cli._PENDING_VERDICT_AT,
        )
        self.assertEqual(
            cli._pending_verdict_created_at(
                [
                    {**matched, "created_at": 1},
                ],
                post,
            ),
            cli._PENDING_VERDICT_AT,
        )
        items = cli._review_context_items(
            {},
            ["new", "other"],
            pending_created_at=["2026-10-01T10:00:00Z"],
        )
        self.assertEqual(items[0]["created_at"], "2026-10-01T10:00:00Z")
        self.assertEqual(items[1]["created_at"], cli._PENDING_VERDICT_AT)

    def test_review_skips_an_unknown_head_and_a_non_list_context(self):
        config = cli.cfg.load_config(str(PROJECTS / "example-android.yaml"))
        args = Namespace(pr=1, root=str(REPO_ROOT))
        ctx = {
            "pr_labels": ["keel:ship"],
            "head_ref": 1,
            "head_sha": "",
            "pr_comments": "nope",
            "pr_reviews": "nope",
            "pr_title": 1,
            "covered_heads": "nope",
        }
        with patch("keel.cli._merge_ledger_record", return_value=None):
            self.assertIsNone(cli._review_insubstantial_problem(args, config, ctx, []))
            ctx["head_sha"] = "abc123"
            self.assertIsNone(cli._review_insubstantial_problem(args, config, ctx, []))

    def test_ship_skips_a_missing_context_and_odd_comment_shapes(self):
        self.assertIsNone(cli._ship_insubstantial_problem(None))
        self.assertIsNone(cli._ship_insubstantial_problem({"head_sha": ""}))
        self.assertIsNone(
            cli._ship_insubstantial_problem(
                {
                    "head_sha": "abc123",
                    "comments": "nope",
                    "reviews": "nope",
                    "covered_heads": "nope",
                    "pr_title": 1,
                }
            )
        )


class TestPullRequestTitle(unittest.TestCase):
    """``verdict_reviewers`` on a landing reads the pull request title (#1590)."""

    def _title(self, result):
        with patch("keel.cli.run_argv", return_value=result):
            return cli._pull_request_title(10, cwd=".")

    def test_reads_a_string_title(self):
        result = CommandResult(True, 0, "", stdout='{"title": "Fix src/keel/evidence.py"}')
        self.assertEqual(self._title(result), "Fix src/keel/evidence.py")

    def test_a_failed_or_unreadable_view_is_blank(self):
        self.assertEqual(self._title(CommandResult(False, 1, "no")), "")
        self.assertEqual(self._title(CommandResult(True, 0, "", stdout="not-json")), "")
        self.assertEqual(self._title(CommandResult(True, 0, "", stdout="[]")), "")
        self.assertEqual(self._title(CommandResult(True, 0, "", stdout="{}")), "")
        self.assertEqual(self._title(CommandResult(True, 0, "", stdout='{"title": 1}')), "")


class TestShipCiVisibility(unittest.TestCase):
    """The ship line must show what CI actually did, not just whether it was red (#675)."""

    GH_UP = runtime.CapabilityReport(
        (
            runtime.Capability("shell", True, "ok", "test"),
            runtime.Capability("git", True, "ok", "test"),
            runtime.Capability("worktree", True, "ok", "test"),
            runtime.Capability("gh", True, "ok", "test"),
            runtime.Capability("gh-auth", True, "ok", "test"),
            runtime.Capability("github-mcp", False, "missing", "test"),
        )
    )

    def _ship(self, conclusion, names, *, config=None, workflows=None):
        import tempfile

        with (
            tempfile.TemporaryDirectory() as d,
            patch("keel.cli.runtime.detect", return_value=self.GH_UP),
            patch("keel.cli.github.pr_head_ref_oid", return_value="abc123"),
            patch("keel.cli.git.rev_parse", return_value="abc123"),
            patch("keel.cli.github.ci_conclusion", return_value=conclusion),
            patch("keel.cli.github.ci_check_names", return_value=names),
            patch("keel.cli.github.ci_workflow_names", return_value=workflows),
        ):
            return run(["ship", config or _write_config("'true'"), "--root", d, "--pr", "7"])

    def test_zero_checks_is_printed_as_zero_not_as_passing(self):
        rc, out, _ = self._ship("", [])
        # Blocking reaches the exit code too, so a script driving ship cannot
        # treat "nothing ran" as a clean run either.
        self.assertEqual(rc, 1)
        self.assertIn("NO CHECKS RAN", out)
        self.assertIn("nothing verified this commit", out)
        self.assertIn("BLOCK", out.upper())

    def test_passing_prints_the_check_count(self):
        # "passing" alone was indistinguishable from "0 checks"; the count is the fact.
        rc, out, _ = self._ship("SUCCESS", ["CI", "CodeQL"])
        self.assertEqual(rc, 0)
        self.assertIn("passing (2 checks)", out)

    def test_one_check_is_singular(self):
        rc, out, _ = self._ship("SUCCESS", ["CI"])
        self.assertEqual(rc, 0)
        self.assertIn("passing (1 check)", out)

    def test_count_is_omitted_when_the_names_could_not_be_read(self):
        # The conclusion call succeeded and the names call did not. Print no count
        # rather than a wrong one — "0 checks" here would be a fact about gh, not
        # about the PR, which is the confusion this whole change removes.
        rc, out, _ = self._ship("SUCCESS", None)
        self.assertEqual(rc, 0)
        self.assertIn("ci            : passing", out)
        self.assertNotIn("check)", out)
        self.assertNotIn("checks)", out)

    def test_a_declared_workflow_that_never_ran_is_named(self):
        config = _write_raw(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\nrepo: x\n"
            "gates: [build]\nknobs:\n  build_gate_cmd: 'true'\n"
            "  ci_workflows:\n    CI: '**'\n    CodeQL: '**'\n"
        )
        # Job names reported, workflow "CI" ran, "CodeQL" never did.
        rc, out, _ = self._ship(
            "SUCCESS", ["test (py3.13 / ubuntu-latest)"], config=config, workflows=["CI"]
        )
        self.assertEqual(rc, 1)
        self.assertIn("ci MISSING", out)
        self.assertIn("CodeQL", out)
        self.assertIn("declared, never ran", out)

    def test_pending_checks_reports_wait_and_pending(self):
        rc, out, _ = self._ship("PENDING", ["keel evidence (required)", "test"])
        self.assertEqual(rc, 0)
        self.assertIn("ci            : pending (2 checks)", out)
        self.assertIn("decision      : WAIT — checks pending", out)

    def test_one_pending_check_is_singular(self):
        rc, out, _ = self._ship("PENDING", ["keel evidence (required)"])
        self.assertEqual(rc, 0)
        self.assertIn("ci            : pending (1 check)", out)
        self.assertIn("decision      : WAIT — checks pending", out)

    def test_mixed_passing_and_pending_checks_reports_wait_and_pending(self):
        rc, out, _ = self._ship("PENDING,SUCCESS", ["keel evidence (required)", "test"])
        self.assertEqual(rc, 0)
        self.assertIn("ci            : pending (2 checks)", out)
        self.assertIn("decision      : WAIT — checks pending", out)

    def test_failing_outranks_pending_in_cli_output(self):
        rc, out, _ = self._ship("FAILURE,PENDING", ["keel evidence (required)", "test"])
        self.assertEqual(rc, 1)
        self.assertIn("ci            : FAILING (2 checks)", out)
        self.assertIn("decision      : BLOCK — CI failing", out)

    def test_pending_count_is_omitted_when_names_unreadable(self):
        rc, out, _ = self._ship("PENDING", None)
        self.assertEqual(rc, 0)
        self.assertIn("ci            : pending\n", out)
        self.assertNotIn("check)", out)
        self.assertNotIn("checks)", out)
        self.assertIn("decision      : WAIT — checks pending", out)


class TestResumeObservation(unittest.TestCase):
    """`keel resume` observes git/gh instead of being told (#635)."""

    def _rec(self, **kw):
        from keel import checkpoint

        base = dict(
            run_id="ship-1",
            command="ship",
            current_step="s9",
            base_branch="main",
            branch="b",
            worktree="/tmp/keel-gone-xyz",
            pull_request=7,
            head_sha="a" * 40,
        )
        base.update(kw)
        return checkpoint.build_checkpoint_record(**base)

    def _args(self, **kw):
        base = dict(root=".", live_pr_state=None, live_worktree_state=None, no_observe=False)
        base.update(kw)
        return Namespace(**base)

    def test_an_explicit_flag_wins_over_observation(self):
        # The offline / fixture path stays available.
        with patch("keel.cli.github.pr_state", return_value="merged") as probe:
            observed = cli._observe_live_state(self._args(live_pr_state="open"), self._rec())
        self.assertEqual(observed["pr"], "open")
        probe.assert_not_called()

    def test_no_observe_reads_nothing(self):
        with patch("keel.cli.github.pr_state") as probe, patch("keel.cli.git.rev_parse") as head:
            observed = cli._observe_live_state(self._args(no_observe=True), self._rec())
        probe.assert_not_called()
        head.assert_not_called()
        self.assertEqual((observed["pr"], observed["worktree"]), ("unknown", "unknown"))

    def test_an_unreadable_gh_is_unknown_not_missing(self):
        """The #675 confusion, not repeated: gh failing says nothing about the PR."""
        with (
            patch("keel.cli.github.pr_state", return_value=None),
            patch("keel.cli.git.rev_parse", return_value=None),
        ):
            observed = cli._observe_live_state(self._args(), self._rec())
        self.assertEqual(observed["pr"], "unknown")

    def test_a_deleted_worktree_is_observed_as_missing(self):
        with (
            patch("keel.cli.github.pr_state", return_value="open"),
            patch("keel.cli.git.rev_parse", return_value=None),
        ):
            observed = cli._observe_live_state(self._args(), self._rec())
        self.assertEqual(observed["worktree"], "missing")

    def test_an_existing_worktree_is_observed_as_present(self):
        import tempfile

        with (
            tempfile.TemporaryDirectory() as d,
            patch("keel.cli.github.pr_state", return_value="open"),
            patch("keel.cli.git.rev_parse", return_value="b" * 40),
        ):
            observed = cli._observe_live_state(self._args(), self._rec(worktree=d))
        self.assertEqual(observed["worktree"], "present")
        self.assertEqual(observed["head_sha"], "b" * 40)

    def test_the_head_is_read_from_the_recorded_worktree_when_it_exists(self):
        # Reading it from the main checkout would compare against the wrong branch.
        import tempfile

        with (
            tempfile.TemporaryDirectory() as d,
            patch("keel.cli.github.pr_state", return_value="open"),
            patch("keel.cli.git.rev_parse", return_value="b" * 40) as head,
        ):
            cli._observe_live_state(self._args(), self._rec(worktree=d))
        self.assertEqual(head.call_args.kwargs["cwd"], d)

    def test_a_missing_worktree_falls_back_to_the_root_for_the_head(self):
        with (
            patch("keel.cli.github.pr_state", return_value="open"),
            patch("keel.cli.git.rev_parse", return_value="b" * 40) as head,
        ):
            cli._observe_live_state(self._args(root="/some/root"), self._rec())
        self.assertEqual(head.call_args.kwargs["cwd"], "/some/root")

    def test_no_checkpoint_observes_nothing(self):
        with patch("keel.cli.github.pr_state") as probe:
            observed = cli._observe_live_state(self._args(), None)
        probe.assert_not_called()
        self.assertIsNone(observed["head_sha"])

    def test_a_checkpoint_without_identifiers_is_safe(self):
        with patch("keel.cli.github.pr_state") as probe, patch("keel.cli.git.rev_parse") as head:
            observed = cli._observe_live_state(
                self._args(), self._rec(pull_request=None, worktree=None, branch=None)
            )
        probe.assert_not_called()
        head.assert_not_called()
        self.assertEqual(observed["pr"], "unknown")


class TestVerifyMergeCommand(unittest.TestCase):
    """keel verify-merge: loud on the silent-revert shape, quiet otherwise (#561)."""

    WINDOW = {
        "branched_at": "2026-07-08T23:02:16Z",
        "merged_at": "2026-07-10T15:19:57Z",
        "base": "main",
        "merge_commit": "7c140f3",
    }

    def _run(
        self,
        *,
        window=WINDOW,
        others=None,
        files_by_pr=None,
        commit_files=None,
        added_by_pr=None,
        parent_contents=None,
        file_contents=None,
        argv_extra=(),
    ):
        files_by_pr = files_by_pr or {}
        added_by_pr = added_by_pr or {}
        parent_contents = parent_contents or {}
        file_contents = file_contents or {}
        with (
            patch("keel.cli.github.pr_merge_window", return_value=window),
            patch("keel.cli.github.prs_merged_between", return_value=others),
            patch("keel.cli.github.commit_files", return_value=commit_files),
            patch("keel.cli.github.pr_files", side_effect=lambda pr, **kw: files_by_pr.get(pr)),
            patch(
                "keel.cli.github.pr_added_lines",
                side_effect=lambda pr, **kw: added_by_pr.get(pr),
            ),
            patch(
                "keel.cli.github.commit_file_content",
                side_effect=lambda sha, path, **kw: (
                    parent_contents.get(path) if sha.endswith("~1") else file_contents.get(path)
                ),
            ),
        ):
            return run(
                ["verify-merge", _write_config("'true'"), "--root", ".", "--pr", "543", *argv_extra]
            )

    def test_the_historical_incident_is_flagged(self):
        """#543 merged after #550 and wrote to #550's files."""
        rc, out, _ = self._run(
            others=[550],
            files_by_pr={
                543: ["website/index.html", "src/keel/github.py"],
                550: ["src/keel/github.py"],
            },
            commit_files=["website/index.html", "src/keel/github.py"],
        )
        self.assertEqual(rc, 1, "drift must be loud in the exit code too")
        self.assertIn("drift", out)
        self.assertIn("src/keel/github.py", out)
        self.assertIn("#550", out)

    def test_a_clean_merge_is_quiet(self):
        rc, out, _ = self._run(
            others=[],
            files_by_pr={543: ["website/index.html"]},
            commit_files=["website/index.html"],
        )
        self.assertEqual(rc, 0)
        self.assertIn("clean", out)

    def test_the_pr_never_overtakes_itself(self):
        # Its own number appearing in the window must not flag every file.
        rc, out, _ = self._run(
            others=[543],
            files_by_pr={543: ["a.py"]},
            commit_files=["a.py"],
        )
        self.assertEqual(rc, 0)
        self.assertIn("clean", out)

    def test_an_unmerged_pr_is_unknown_not_clean(self):
        # GraphQL is reachable, so the unreadable window is a fact about the pull
        # request and not about the wire — which is exactly what the probe is for
        # (#1175). Without it, "no merge commit yet" and "the endpoint is blocked"
        # look identical from here, and the report would be rebuilt over REST.
        with patch.object(cli.github, "graphql_available", return_value=True):
            rc, out, _ = self._run(window=None)
        self.assertEqual(rc, 2, "not looking is not a pass")
        self.assertIn("unknown", out)
        self.assertIn("no merge commit", out)

    def test_json_output(self):
        rc, out, _ = self._run(
            others=[550],
            files_by_pr={543: ["a.py"], 550: ["a.py"]},
            commit_files=["a.py"],
            argv_extra=("--json",),
        )
        payload = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertEqual(payload["status"], "drift")
        self.assertEqual(payload["overtaken"], {"a.py": 550})
        self.assertEqual(payload["pull_request"], 543)

    def test_an_explicit_merge_sha_skips_the_lookup(self):
        rc, out, _ = self._run(
            others=[],
            files_by_pr={543: ["a.py"]},
            commit_files=["a.py"],
            argv_extra=("--merge-sha", "deadbeef"),
        )
        self.assertEqual(rc, 0)
        self.assertIn("clean", out)

    def test_an_unreadable_overtaking_list_does_not_claim_clean_falsely(self):
        """The inputs are otherwise a textbook `clean`, so only the guard can save it.

        The previous version of this test passed for the wrong reason: it also
        supplied mismatched file lists, so the report landed in `out-of-scope`
        and would have read the same with the guard deleted. Here the landed and
        intended lists are identical and there is nothing overtaking — every
        other signal says `clean` — so `unknown` can only come from noticing
        that the overtaking list could not be read.
        """
        rc, out, _ = self._run(
            others=None,
            files_by_pr={543: ["a.py"]},
            commit_files=["a.py"],
        )
        self.assertEqual(rc, 2, "an unreadable input must not exit 0")
        self.assertIn("unknown", out)
        self.assertNotIn("clean", out)
        self.assertIn("merged alongside", out, "the report must name what it could not read")

    def test_an_unreadable_file_list_for_an_overtaking_pr_is_also_unknown(self):
        """The second `or []`: the inner per-PR lookup could fail on its own."""
        rc, out, _ = self._run(
            others=[550],
            files_by_pr={543: ["a.py"]},  # 550 resolves to None
            commit_files=["a.py"],
        )
        self.assertEqual(rc, 2)
        self.assertIn("unknown", out)
        self.assertNotIn("clean", out)

    def test_a_collision_already_found_survives_an_unreadable_sibling(self):
        """Incompleteness must not bury a positive finding.

        #999 is unreadable, but #550 was read and genuinely collides on `a.py`.
        Aborting the scan at #999 — or letting "something was unreadable" override
        the verdict — downgrades a named `drift` to an anonymous `unknown` because
        an *unrelated* pull request was rate-limited, silencing the one signal this
        command exists to raise. This is the same rule `judge_pins` applies to
        unreachable repositories: collect, keep judging, report what you found.
        """
        rc, out, _ = self._run(
            others=[550, 999],
            files_by_pr={543: ["a.py"], 550: ["a.py"]},  # 999 resolves to None
            commit_files=["a.py"],
        )
        self.assertEqual(rc, 1, "a collision that was seen must stay loud")
        self.assertIn("drift", out)
        self.assertIn("a.py", out)
        self.assertIn("#550", out)

    def test_an_unreadable_merge_commit_is_unknown(self):
        rc, out, _ = self._run(
            others=[],
            files_by_pr={543: ["a.py"]},
            commit_files=None,
        )
        self.assertEqual(rc, 2)
        self.assertIn("unknown", out)
        self.assertNotIn("clean", out)
        self.assertIn("merge commit", out)
        # `verify_merge(None)` emits its own "could not read the merge commit's
        # file list" reason, so asserting that phrase alone cannot tell whether
        # this input was accounted for. The tail naming the open questions can.
        self.assertIn("nothing could be checked", out)

    def test_the_reason_names_every_input_that_could_not_be_read(self):
        """One line per unreadable input, so a human knows what to retry."""
        rc, out, _ = self._run(
            others=None,
            files_by_pr={},
            commit_files=None,
        )
        self.assertEqual(rc, 2)
        for phrase in (
            "the merge commit's file list",
            "the pull requests merged alongside this one",
            "this pull request's own file list",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, out)

    def test_an_unreadable_intended_list_is_unknown_not_clean(self):
        """Losing the PR's own file list silently downgrades the check.

        With `intended` missing, `verify_merge` skips the out-of-scope signal
        entirely and still prints `clean` — a weaker check reporting the same
        word as the full one.
        """
        rc, out, _ = self._run(
            others=[],
            files_by_pr={},  # 543 itself resolves to None
            commit_files=["a.py"],
        )
        self.assertEqual(rc, 2)
        self.assertIn("unknown", out)
        self.assertNotIn("clean", out)

    def test_an_out_of_scope_finding_survives_an_unreadable_sibling(self):
        """The same rule as drift: a finding is an answer.

        `b.py` landed and the PR never listed it — that is a complete answer to
        the scope question, using only inputs that were read. Replacing the
        report because the *overtaking* lookup failed resets `unexpected` and
        `landed_count` to empty, deleting the evidence for a question that was
        answered.
        """
        rc, out, _ = self._run(
            others=None,  # unreadable, and unrelated to the scope question
            files_by_pr={543: ["a.py"]},
            commit_files=["a.py", "b.py"],
            argv_extra=("--json",),
        )
        report = json.loads(out)
        self.assertEqual(report["status"], "out-of-scope")
        self.assertEqual(report["unexpected"], ["b.py"], "the finding was erased")
        self.assertEqual(report["landed_count"], 2, "the counts were reset")
        self.assertTrue(report["incomplete"], "incompleteness is not recorded")
        self.assertIn("could not read", report["reason"])
        # The finding is kept, and the exit code still says "could not look".
        # Drift is what the unreadable input cost us, and `out-of-scope` says
        # nothing about drift — exiting 0 would wave through the merge whose
        # riskier question went unanswered.
        self.assertEqual(rc, 2, "an incomplete check must not report a pass")

    def test_the_reason_names_only_the_questions_it_could_not_answer(self):
        """Claiming drift was unanswerable when it was answered is a false report.

        Only the PR's own file list is missing here. The merge commit was read
        and the overtaking set was complete, so drift *was* checked.
        """
        rc, out, _ = self._run(
            others=[],
            files_by_pr={},  # 543 itself unreadable
            commit_files=["a.py"],
        )
        self.assertEqual(rc, 2)
        self.assertIn("scope could not be checked", out)
        self.assertNotIn("drift could not be checked", out)

    def test_a_complete_out_of_scope_check_still_exits_zero(self):
        """The counterweight: incompleteness is what raises the code, not the finding.

        With every input readable, `out-of-scope` is a full answer — usually an
        identical change already on the base. If it started exiting 2, the code
        would stop meaning "could not look".
        """
        rc, out, _ = self._run(
            others=[],
            files_by_pr={543: ["a.py"]},
            commit_files=["a.py", "b.py"],
        )
        self.assertEqual(rc, 0)
        self.assertIn("out-of-scope", out)

    def test_a_bad_config_path_fails_cleanly(self):
        rc, _, err = run(["verify-merge", "/nope/x.yaml", "--pr", "1"])
        self.assertEqual(rc, 1)
        self.assertIn("no such config", err)

    def test_an_invalid_config_fails_cleanly(self):
        bad = _write_raw("extends: nope\ncore_version: '^0.1'\nbase_branch: main\n")
        rc, _, err = run(["verify-merge", bad, "--pr", "1"])
        self.assertEqual(rc, 1)
        self.assertIn("invalid keel config", err)

    def test_shared_file_with_surviving_lines_is_clean(self):
        rc, out, _ = self._run(
            others=[550],
            files_by_pr={543: ["CHANGELOG.md"], 550: ["CHANGELOG.md"]},
            commit_files=["CHANGELOG.md"],
            added_by_pr={550: {"CHANGELOG.md": ["- entry 550"]}},
            parent_contents={"CHANGELOG.md": "# Changelog\n- entry 550\n"},
            file_contents={"CHANGELOG.md": "# Changelog\n- entry 550\n- entry 543\n"},
            argv_extra=("--json",),
        )
        payload = json.loads(out)
        self.assertEqual(rc, 0, payload)
        self.assertEqual(payload["status"], "clean")
        self.assertEqual(payload["reason"], "clean (1 shared files, 0 lost lines)")
        self.assertEqual(payload["lost_lines"], {})
        self.assertEqual(payload["unverifiable"], [])

    def test_shared_file_with_lost_lines_reports_drift(self):
        rc, out, _ = self._run(
            others=[550],
            files_by_pr={543: ["a.py"], 550: ["a.py"]},
            commit_files=["a.py"],
            added_by_pr={550: {"a.py": ["missing_line = 1"]}},
            parent_contents={"a.py": "missing_line = 1\nother_line = 2\n"},
            file_contents={"a.py": "other_line = 2\n"},
            argv_extra=("--json",),
        )
        payload = json.loads(out)
        self.assertEqual(rc, 1, payload)
        self.assertEqual(payload["status"], "drift")
        self.assertEqual(
            payload["lost_lines"],
            {"a.py": {"pr": 550, "count": 1, "samples": ["missing_line = 1"]}},
        )

    def test_shared_file_with_two_overtaking_prs_reports_drift_when_second_pr_lines_lost(self):
        rc, out, _ = self._run(
            others=[550, 551],
            files_by_pr={
                543: ["CHANGELOG.md"],
                550: ["CHANGELOG.md"],
                551: ["CHANGELOG.md", "CHANGELOG.md"],
            },
            commit_files=["CHANGELOG.md"],
            added_by_pr={
                550: {"CHANGELOG.md": ["- entry 550"]},
                551: {"CHANGELOG.md": ["- entry 551"]},
            },
            parent_contents={"CHANGELOG.md": "# Changelog\n- entry 550\n- entry 551\n"},
            file_contents={"CHANGELOG.md": "# Changelog\n- entry 550\n- entry 543\n"},
            argv_extra=("--json",),
        )
        payload = json.loads(out)
        self.assertEqual(rc, 1, payload)
        self.assertEqual(payload["status"], "drift")
        self.assertEqual(payload["overtaken"], {"CHANGELOG.md": 551})
        self.assertEqual(
            payload["lost_lines"],
            {"CHANGELOG.md": {"pr": 551, "count": 1, "samples": ["- entry 551"]}},
        )

    def test_shared_file_with_later_pr_removal_is_clean(self):
        rc, out, _ = self._run(
            others=[551, 550],
            files_by_pr={
                543: ["a.py"],
                550: ["a.py"],
                551: ["a.py"],
            },
            commit_files=["a.py"],
            added_by_pr={
                550: {"a.py": ["x = 1"]},
                551: {"a.py": ["x = 2"]},
            },
            parent_contents={"a.py": "x = 2\ny = 3\n"},
            file_contents={"a.py": "x = 2\ny = 3\n"},
            argv_extra=("--json",),
        )
        payload = json.loads(out)
        self.assertEqual(rc, 0, payload)
        self.assertEqual(payload["status"], "clean")
        self.assertEqual(payload["lost_lines"], {})


class TestMergeCheckpointGate(unittest.TestCase):
    """The s10 checkpoint gate in `keel merge` (audit GAP-13)."""

    def _run_merge(self, *, config, root, extra=(), run_id="RUN-1"):
        fake_report = _merge_capability_report()
        with (
            patch("keel.cli.runtime.detect", return_value=fake_report),
            patch("keel.cli.window.is_merge_open", return_value=True),
            patch(
                "keel.cli.github.pr_merge_snapshot",
                return_value=_json_result(
                    {
                        "headRefOid": "abc",
                        "mergeStateStatus": "CLEAN",
                        "statusCheckRollup": [{"conclusion": "SUCCESS"}],
                    }
                ),
            ),
            patch(
                "keel.cli._verify_merge_evidence",
                return_value={
                    "head_sha": "abc",
                    "enforced": True,
                    "verification": {"status": "pass", "missing": []},
                },
            ),
            patch("keel.cli.ledger.read_records", return_value=[]),
            patch("keel.cli.ledger.gates_pass_for_head", return_value=(True, {"run_id": run_id})),
            patch(
                "keel.cli._merge_drift_report",
                return_value={"status": "clean", "reason": "no overtaking merge"},
            ),
            patch("keel.cli.github.merge_pr", return_value=_proc("merged")),
        ):
            argv = [
                "merge",
                config,
                "--root",
                root,
                "--pr",
                "123",
                "--approve-scope",
                "filesystem,git,github",
                "--operator",
                "tester",
                "--json",
            ]
            argv += list(extra)
            return run(argv)

    def _write_checkpoint(self, root, config_path, *, run_id="RUN-1", step="s10"):
        config = cli.cfg.load_config(config_path)
        path = cli.checkpoint.resolve_path(root, config)
        record = cli.checkpoint.build_checkpoint_record(
            run_id=run_id,
            command="ship",
            current_step=step,
            base_branch="main",
            branch="feat/x",
            pull_request=123,
        )
        cli.checkpoint.write_checkpoint(path, record)

    def test_no_checkpoint_config_merges_advisory_skip(self):
        # keel.yaml (the default _merge_args config) has no reports.checkpoint.
        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = self._run_merge(config=str(PROJECTS / "keel.yaml"), root=d)
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertTrue(data["merged"])
        self.assertFalse(data["checkpoint_gate"]["enforced"])
        self.assertEqual(data["checkpoint_gate"]["status"], "advisory-skip")

    def test_merge_proceeds_with_covering_checkpoint_at_s10(self):
        config = _write_config_with_checkpoint("'true'")
        with tempfile.TemporaryDirectory() as d:
            self._write_checkpoint(d, config, run_id="RUN-1", step="s10")
            rc, out, _ = self._run_merge(config=config, root=d)
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertTrue(data["merged"])
        self.assertTrue(data["checkpoint_gate"]["enforced"])
        self.assertEqual(data["checkpoint_gate"]["status"], "covered")

    def _read_checkpoint(self, root, config_path):
        config = cli.cfg.load_config(config_path)
        return cli.checkpoint.read_checkpoint(cli.checkpoint.resolve_path(root, config))

    def test_a_landed_merge_is_written_into_the_runs_checkpoint(self):
        # #1448: the checkpoint the gate required at s10 used to stay at s10 "not-started".
        config = _write_config_with_checkpoint("'true'")
        with tempfile.TemporaryDirectory() as d:
            self._write_checkpoint(d, config, run_id="RUN-1", step="s10")
            rc, out, _ = self._run_merge(config=config, root=d)
            record = self._read_checkpoint(d, config)
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(
            data["checkpoint_update"], {"updated": True, "run_id": "RUN-1", "current_step": "s11"}
        )
        self.assertEqual(record["state"]["merge"], "merged")
        self.assertEqual(record["position"]["current_step"], "s11")
        self.assertIn("s10", record["position"]["completed_steps"])

    def test_a_dry_run_or_a_refused_merge_leaves_the_checkpoint_alone(self):
        config = _write_config_with_checkpoint("'true'")
        with tempfile.TemporaryDirectory() as d:
            self._write_checkpoint(d, config, run_id="RUN-1", step="s10")
            rc, out, _ = self._run_merge(config=config, root=d, extra=["--dry-run"])
            self.assertEqual(rc, 0)
            self.assertNotIn("checkpoint_update", json.loads(out))
            self.assertEqual(self._read_checkpoint(d, config)["state"]["merge"], "not-started")
        with tempfile.TemporaryDirectory() as d:
            self._write_checkpoint(d, config, run_id="RUN-1", step="s6")
            rc, _, _ = self._run_merge(config=config, root=d)
            self.assertEqual(rc, 1)
            self.assertEqual(self._read_checkpoint(d, config)["position"]["current_step"], "s6")

    def test_another_runs_checkpoint_is_not_rewritten(self):
        config = _write_config_with_checkpoint("'true'")
        with tempfile.TemporaryDirectory() as d:
            self._write_checkpoint(d, config, run_id="RUN-OTHER", step="s10")
            rc, out, _ = self._run_merge(config=config, root=d, extra=["--no-checkpoint-gate"])
            record = self._read_checkpoint(d, config)
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(out)["checkpoint_update"],
            {"updated": False, "reason": "no checkpoint for run RUN-1"},
        )
        self.assertEqual(record["state"]["merge"], "not-started")

    def test_a_merge_with_no_run_id_has_no_checkpoint_to_update(self):
        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = self._run_merge(config=str(PROJECTS / "keel.yaml"), root=d, run_id=None)
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(out)["checkpoint_update"], {"updated": False, "reason": "no run-id"}
        )

    def test_a_checkpoint_that_is_not_utf8_does_not_fail_a_landed_merge(self):
        config = _write_config_with_checkpoint("'true'")
        with tempfile.TemporaryDirectory() as d:
            path = cli.checkpoint.resolve_path(d, cli.cfg.load_config(config))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"\xff\xfe not utf-8")
            rc, out, _ = self._run_merge(config=config, root=d, extra=["--no-checkpoint-gate"])
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertTrue(data["merged"])
        self.assertFalse(data["checkpoint_update"]["updated"])
        self.assertIn("checkpoint not updated", data["checkpoint_update"]["reason"])

    def test_a_checkpoint_that_cannot_be_written_does_not_fail_a_landed_merge(self):
        config = _write_config_with_checkpoint("'true'")
        with tempfile.TemporaryDirectory() as d:
            self._write_checkpoint(d, config, run_id="RUN-1", step="s10")
            with patch("keel.cli.checkpoint.write_checkpoint", side_effect=OSError("disk full")):
                rc, out, _ = self._run_merge(config=config, root=d)
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertTrue(data["merged"])
        self.assertFalse(data["checkpoint_update"]["updated"])
        self.assertIn("disk full", data["checkpoint_update"]["reason"])

    def test_merge_refused_when_checkpoint_missing(self):
        config = _write_config_with_checkpoint("'true'")
        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = self._run_merge(config=config, root=d)
            data = json.loads(out)
            self.assertEqual(rc, 1)
            self.assertFalse(data["merged"])
            self.assertEqual(data["checkpoint_gate"]["status"], "missing")
            self.assertIn("no current checkpoint for run RUN-1 at step s10", data["reason"])
            self.assertIn("write it: `keel checkpoint ", data["reason"])
            cmd = data["reason"].split(": `", 1)[1].rstrip("`")
            self.assertEqual(run(shlex.split(cmd)[1:])[0], 0)
            rc2, out2, _ = self._run_merge(config=config, root=d)
        self.assertEqual(rc2, 0)
        self.assertTrue(json.loads(out2)["merged"])

    def test_merge_refused_when_checkpoint_is_for_another_run(self):
        config = _write_config_with_checkpoint("'true'")
        with tempfile.TemporaryDirectory() as d:
            self._write_checkpoint(d, config, run_id="RUN-OLD", step="s10")
            rc, out, _ = self._run_merge(config=config, root=d, run_id="RUN-NEW")
            data = json.loads(out)
            self.assertEqual(rc, 1)
            self.assertEqual(data["checkpoint_gate"]["status"], "missing")
            self.assertIn(
                "no current checkpoint for run RUN-NEW at step s10 (checkpoint is for run RUN-OLD)",
                data["reason"],
            )
            self.assertIn("write it: `keel checkpoint ", data["reason"])
            cmd = data["reason"].split(": `", 1)[1].rstrip("`")
            self.assertEqual(run(shlex.split(cmd)[1:])[0], 0)
            rc2, out2, _ = self._run_merge(config=config, root=d, run_id="RUN-NEW")
        self.assertEqual(rc2, 0)
        self.assertTrue(json.loads(out2)["merged"])

    def test_merge_refused_when_checkpoint_is_stale_step(self):
        config = _write_config_with_checkpoint("'true'")
        with tempfile.TemporaryDirectory() as d:
            self._write_checkpoint(d, config, run_id="RUN-1", step="s6")
            rc, out, _ = self._run_merge(config=config, root=d)
            data = json.loads(out)
            self.assertEqual(rc, 1)
            self.assertFalse(data["merged"])
            self.assertEqual(data["checkpoint_gate"]["status"], "stale-step")
            self.assertIn("run is at s6", data["reason"])
            self.assertIn("advance it: `keel checkpoint ", data["reason"])
            cmd = data["reason"].split(": `", 1)[1].rstrip("`")
            self.assertEqual(run(shlex.split(cmd)[1:])[0], 0)
            rc2, out2, _ = self._run_merge(config=config, root=d)
        self.assertEqual(rc2, 0)
        self.assertTrue(json.loads(out2)["merged"])

    def test_merge_refused_when_no_run_id_available(self):
        config = _write_config_with_checkpoint("'true'")
        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = self._run_merge(config=config, root=d, run_id=None)
        data = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertEqual(data["checkpoint_gate"]["status"], "missing")
        self.assertIn("no run-id is available", data["reason"])
        self.assertIn("--no-checkpoint-gate --operator tester", data["reason"])
        gate_payload, gate_error = cli._checkpoint_gate(
            Namespace(no_checkpoint_gate=False, root=".", path=config, pr=123),
            cli.cfg.load_config(config),
            run_id=None,
            operator=None,
        )
        self.assertEqual(gate_payload["status"], "missing")
        self.assertIn("--no-checkpoint-gate --operator <operator>", gate_error)

    def test_explicit_run_id_overrides_gates_pass_run_id(self):
        config = _write_config_with_checkpoint("'true'")
        with tempfile.TemporaryDirectory() as d:
            self._write_checkpoint(d, config, run_id="RUN-XYZ", step="s10")
            rc, out, _ = self._run_merge(
                config=config, root=d, run_id="RUN-1", extra=["--run-id", "RUN-XYZ"]
            )
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(data["checkpoint_gate"]["run_id"], "RUN-XYZ")
        self.assertEqual(data["checkpoint_gate"]["status"], "covered")

    def test_no_checkpoint_gate_bypass_records_operator(self):
        config = _write_config_with_checkpoint("'true'")
        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = self._run_merge(config=config, root=d, extra=["--no-checkpoint-gate"])
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertTrue(data["merged"])
        gate = data["checkpoint_gate"]
        self.assertEqual(gate["status"], "bypassed")
        self.assertTrue(gate["bypassed"])
        self.assertEqual(gate["operator"], "tester")

    def test_merge_without_run_id_autostamps_gates_run_id(self):
        config = _write_config_with_checkpoint("'true'")
        with tempfile.TemporaryDirectory() as d:
            self._write_checkpoint(d, config, run_id="RUN-FALLBACK", step="s10")
            with patch("keel.cli._autostamp") as mock_stamp:
                rc, out, _ = self._run_merge(config=config, root=d, run_id="RUN-FALLBACK")
            self.assertEqual(rc, 0)
            mock_stamp.assert_called_once()
            args, kwargs = mock_stamp.call_args
            # Positional arguments: (config, root, command, run_id, phase)
            self.assertEqual(args[3], "RUN-FALLBACK")
            self.assertEqual(kwargs.get("status"), "merged")

    def test_no_checkpoint_gate_bypass_requires_named_operator(self):
        config = _write_config_with_checkpoint("'true'")
        fake_report = _merge_capability_report()
        with (
            tempfile.TemporaryDirectory() as d,
            patch("keel.cli.runtime.detect", return_value=fake_report),
            patch("keel.cli.window.is_merge_open", return_value=True),
            patch(
                "keel.cli.github.pr_merge_snapshot",
                return_value=_json_result(
                    {
                        "headRefOid": "abc",
                        "mergeStateStatus": "CLEAN",
                        "statusCheckRollup": [{"conclusion": "SUCCESS"}],
                    }
                ),
            ),
            patch(
                "keel.cli._verify_merge_evidence",
                return_value={
                    "head_sha": "abc",
                    "enforced": True,
                    "verification": {"status": "pass", "missing": []},
                },
            ),
            patch("keel.cli.ledger.read_records", return_value=[]),
            patch("keel.cli.ledger.gates_pass_for_head", return_value=(True, {"run_id": "RUN-1"})),
        ):
            rc, out, _ = run(
                [
                    "merge",
                    config,
                    "--root",
                    d,
                    "--pr",
                    "123",
                    "--approve-scope",
                    "filesystem,git,github",
                    "--no-checkpoint-gate",
                    "--json",
                ]
            )
        data = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertEqual(data["checkpoint_gate"]["status"], "bypass-refused")
        self.assertIn("requires a named --operator", data["reason"])

    def test_human_output_shows_checkpoint_gate_status(self):
        config = _write_config_with_checkpoint("'true'")
        fake_report = _merge_capability_report()
        with (
            tempfile.TemporaryDirectory() as d,
            patch("keel.cli.runtime.detect", return_value=fake_report),
            patch("keel.cli.window.is_merge_open", return_value=True),
            patch(
                "keel.cli.github.pr_merge_snapshot",
                return_value=_json_result(
                    {
                        "headRefOid": "abc",
                        "mergeStateStatus": "CLEAN",
                        "statusCheckRollup": [{"conclusion": "SUCCESS"}],
                    }
                ),
            ),
            patch(
                "keel.cli._verify_merge_evidence",
                return_value={
                    "head_sha": "abc",
                    "enforced": True,
                    "verification": {"status": "pass", "missing": []},
                },
            ),
            patch("keel.cli.ledger.read_records", return_value=[]),
            patch("keel.cli.ledger.gates_pass_for_head", return_value=(True, {"run_id": "RUN-1"})),
        ):
            rc, out, _ = run(
                [
                    "merge",
                    config,
                    "--root",
                    d,
                    "--pr",
                    "123",
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                ]
            )
        self.assertEqual(rc, 1)
        self.assertIn("checkpoint: missing", out)

    def test_invalid_checkpoint_file_is_reported(self):
        config = _write_config_with_checkpoint("'true'")
        with tempfile.TemporaryDirectory() as d:
            cfg = cli.cfg.load_config(config)
            path = cli.checkpoint.resolve_path(d, cfg)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{ not json", encoding="utf-8")
            rc, out, _ = self._run_merge(config=config, root=d)
        data = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertEqual(data["checkpoint_gate"]["status"], "invalid")
        self.assertIn("invalid checkpoint", data["reason"])


class TestStandaloneCommands(unittest.TestCase):
    def test_implement_json_dry_run_contract(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(
                [
                    "implement",
                    _write_config("'true'"),
                    "76",
                    "--root",
                    d,
                    "--dry-run",
                    "--json",
                    "--delegate",
                    "codex",
                ]
            )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["contract"]["command"], "implement")
        self.assertEqual(data["contract"]["workflow_profile"]["profile"], "standalone-step")
        self.assertEqual(data["contract"]["operator_consent"]["status"], "not-required-dry-run")
        self.assertIn("git", data["contract"]["required_capabilities"])
        self.assertEqual(data["result"]["target"], "issue #76")
        self.assertFalse(data["result"]["handoff"]["merges"])
        self.assertEqual(data["result"]["implementer"]["selected"], "codex")

    def test_implement_live_blocks_without_consent(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(
                ["implement", _write_config("'true'"), "76", "--root", d, "--live", "--json"]
            )
        self.assertEqual(rc, 1)
        data = json.loads(out)
        op_consent = data["contract"]["operator_consent"]
        self.assertEqual(op_consent["status"], "missing")
        self.assertIn("filesystem", op_consent["missing_scope"])
        self.assertIn("result", data)
        self.assertEqual(data.get("error"), consent.missing_consent_reason(op_consent))
        self.assertIn("filesystem", data["error"])
        self.assertIn("--approve-scope", data["error"])

    def test_implement_live_accepts_consent(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(
                [
                    "implement",
                    _write_config("'true'"),
                    "76",
                    "--root",
                    d,
                    "--live",
                    "--json",
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                ]
            )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["contract"]["mode"], "live")
        self.assertEqual(data["contract"]["operator_consent"]["status"], "approved")

    def test_implement_live_json_blocks_non_ready_issue(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(
                [
                    "implement",
                    _write_config("'true'"),
                    "76",
                    "--root",
                    d,
                    "--live",
                    "--json",
                    "--issue-title",
                    "Ambiguous implement",
                    "--issue-body",
                    "TBD.",
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                ]
            )
        self.assertEqual(rc, 1)
        data = json.loads(out)
        intake = data["contract"]["issue_intake"]
        self.assertEqual(intake["status"], "needs-input")
        self.assertIs(intake.get("blocking"), True)
        self.assertEqual(intake.get("enforcement"), "enforced")
        self.assertEqual(
            data.get("error"), f"issue intake: {intake['status']} — {intake['reason']}"
        )
        self.assertIn("result", data)

    def test_implement_live_json_allows_ready_issue(self):
        import tempfile

        body = (
            "## Problem\nImplementers need intake context.\n\n"
            "## Deliverable\nExpose readiness to implement.\n\n"
            "## Acceptance criteria\n"
            "- Ready implement preflight succeeds.\n"
        )
        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(
                [
                    "implement",
                    _write_config("'true'"),
                    "76",
                    "--root",
                    d,
                    "--live",
                    "--json",
                    "--issue-title",
                    "Implement intake",
                    "--issue-body",
                    body,
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                ]
            )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["contract"]["issue_intake"]["status"], "ready")
        self.assertIn("result", data)

    def test_implement_live_human_blocks_non_ready_issue(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, _, err = run(
                [
                    "implement",
                    _write_config("'true'"),
                    "76",
                    "--root",
                    d,
                    "--live",
                    "--issue-title",
                    "Ambiguous implement",
                    "--issue-body",
                    "TBD.",
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                ]
            )
        self.assertEqual(rc, 1)
        self.assertIn("issue intake: needs-input", err)
        self.assertIn("question:", err)

    def test_ci_check_json_contract_is_read_only(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(
                ["ci-check", _write_config("'true'"), "--root", d, "--pr", "104", "--json"]
            )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["contract"]["command"], "ci-check")
        self.assertEqual(
            data["contract"]["workflow_profile"]["profile"],
            "standalone-diagnostic",
        )
        self.assertEqual(data["contract"]["operator_consent"]["status"], "not-required-read-only")
        self.assertFalse(data["contract"]["operator_consent"]["would_require_operator_consent"])
        self.assertEqual(data["result"]["target"], "PR #104")
        self.assertTrue(data["result"]["diagnostics"]["read_only"])
        self.assertTrue(data["result"]["routing"]["never_direct_merge"])

    def test_ci_check_does_not_inherit_project_mutation_requirements(self):
        p = _write_raw(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\nrepo: x\n"
            "gates: [build]\nknobs:\n  build_gate_cmd: 'true'\n"
            "  required_capabilities: [release-publish]\n"
            "  ci_workflows:\n    ci: CI\n"
        )
        rc, out, _ = run(["ci-check", p, "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertNotIn("release-publish", data["contract"]["required_capabilities"])
        self.assertFalse(data["contract"]["operator_consent"]["would_require_operator_consent"])

    def test_morning_json_contract_surfaces_health_reports_and_deferrals(self):
        import tempfile

        fake_report = runtime.CapabilityReport(
            (
                runtime.Capability("shell", False, "missing", "test"),
                runtime.Capability("gh", False, "missing", "test"),
                runtime.Capability("gh-auth", False, "missing", "test"),
            )
        )
        with (
            tempfile.TemporaryDirectory() as d,
            patch("keel.cli.runtime.detect", return_value=fake_report),
        ):
            rc, out, _ = run(
                [
                    "morning",
                    str(PROJECTS / "example-flutter.yaml"),
                    "--root",
                    d,
                    "--since",
                    "yesterday",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["contract"]["command"], "morning")
        self.assertEqual(data["contract"]["workflow_profile"]["profile"], "daily-brief")
        self.assertEqual(data["result"]["target"], "since yesterday")
        self.assertEqual(data["result"]["brief"]["reports"]["morning"]["path"], "reports/morning/")
        self.assertEqual(data["result"]["brief"]["health_providers"][0]["status"], "unavailable")
        self.assertEqual(
            data["result"]["brief"]["missing_optional_policy"], "unavailable-not-success"
        )

    def test_morning_does_not_inherit_project_mutation_requirements(self):
        p = _write_raw(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\nrepo: x\n"
            "gates: [build]\nknobs:\n  build_gate_cmd: 'true'\n"
            "  required_capabilities: [release-publish]\n"
            "policy_pack:\n  name: x\n  health_providers:\n"
            "    status:\n      kind: project-command\n"
            "      command: .keel/health/status\n"
            "      optional_capabilities: [shell]\n"
        )
        rc, out, _ = run(["morning", p, "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertNotIn("release-publish", data["contract"]["required_capabilities"])
        self.assertIn("shell", data["contract"]["optional_capabilities"])
        self.assertFalse(data["result"]["execution"]["runs_project_health_commands"])

    def test_morning_requirement_ignores_non_map_health_provider(self):
        config = cli.cfg.ProjectConfig(
            extends="keel",
            core_version="^0.1",
            base_branch="main",
            knobs=cli.cfg.Knobs(build_gate_cmd="true"),
            policy_pack={
                "name": "edge",
                "health_providers": {
                    "invalid": "not-a-provider-map",
                    "valid": {
                        "kind": "external",
                        "required_capabilities": ["firebase"],
                    },
                },
            },
        )
        requirement = runtime.morning_capability_requirement(config)
        self.assertEqual(requirement.required, ("firebase",))

    def test_wrap_json_contract_surfaces_session_reports_and_worktree_guard(self):
        import tempfile

        fake_report = runtime.CapabilityReport(
            (
                runtime.Capability("shell", True, "ok", "test"),
                runtime.Capability("git", True, "ok", "test"),
                runtime.Capability("worktree", True, "ok", "test"),
                runtime.Capability("gh", False, "missing", "test"),
                runtime.Capability("gh-auth", False, "missing", "test"),
            )
        )
        with (
            tempfile.TemporaryDirectory() as d,
            patch("keel.cli.runtime.detect", return_value=fake_report),
        ):
            rc, out, _ = run(
                [
                    "wrap",
                    str(PROJECTS / "example-flutter.yaml"),
                    "feat: finish session",
                    "--root",
                    d,
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["contract"]["command"], "wrap")
        self.assertEqual(data["contract"]["workflow_profile"]["profile"], "session-wrap")
        self.assertEqual(data["result"]["target"], "feat: finish session")
        self.assertTrue(
            data["result"]["session"]["wrap"]["workspace_preflight"][
                "must_run_from_linked_worktree"
            ]
        )
        self.assertFalse(data["result"]["execution"]["creates_prs"])

    def test_overnight_json_contract_uses_ship_window_and_handoff(self):
        import tempfile

        fake_report = runtime.CapabilityReport(
            (
                runtime.Capability("shell", True, "ok", "test"),
                runtime.Capability("git", True, "ok", "test"),
                runtime.Capability("worktree", True, "ok", "test"),
                runtime.Capability("gh", False, "missing", "test"),
                runtime.Capability("gh-auth", False, "missing", "test"),
            )
        )
        with (
            tempfile.TemporaryDirectory() as d,
            patch("keel.cli.runtime.detect", return_value=fake_report),
        ):
            rc, out, _ = run(
                [
                    "overnight",
                    str(PROJECTS / "example-flutter.yaml"),
                    "6",
                    "--max",
                    "3",
                    "--root",
                    d,
                    "--review-comments",
                    "summary",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["contract"]["command"], "overnight")
        self.assertEqual(data["contract"]["workflow_profile"]["profile"], "session-overnight")
        self.assertEqual(data["result"]["target"], "6h session (max 3)")
        self.assertTrue(data["result"]["session"]["overnight"]["mode_source"]["shared_with_ship"])
        self.assertTrue(
            data["result"]["session"]["overnight"]["ship_handoff"]["passes_operator_consent_scope"]
        )
        self.assertFalse(data["result"]["execution"]["merges"])

    def test_work_block_json_contract_surfaces_shared_queue_primitive(self):
        import tempfile

        fake_report = runtime.CapabilityReport(
            (
                runtime.Capability("shell", True, "ok", "test"),
                runtime.Capability("git", True, "ok", "test"),
                runtime.Capability("worktree", True, "ok", "test"),
                runtime.Capability("gh", False, "missing", "test"),
                runtime.Capability("gh-auth", False, "missing", "test"),
            )
        )
        with (
            tempfile.TemporaryDirectory() as d,
            patch("keel.cli.runtime.detect", return_value=fake_report),
        ):
            rc, out, _ = run(
                [
                    "work-block",
                    str(PROJECTS / "example-flutter.yaml"),
                    "146",
                    "172",
                    "--max",
                    "2",
                    "--root",
                    d,
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["contract"]["command"], "work-block")
        self.assertEqual(
            data["contract"]["workflow_profile"]["profile"],
            "session-work-block-daytime",
        )
        self.assertEqual(data["result"]["target"], "issues #146, #172 (max 2)")
        self.assertEqual(data["result"]["session"]["work_block"]["mode"], "daytime")
        self.assertTrue(
            data["result"]["session"]["daytime"]["ship_handoff"][
                "refreshes_readiness_between_issues"
            ]
        )
        self.assertIn(
            "pr_open_not_merged",
            data["result"]["session"]["work_block"]["final_report"]["outcome_buckets"],
        )

    def test_work_block_queue_selector_target(self):
        import tempfile

        fake_report = runtime.CapabilityReport(
            (
                runtime.Capability("shell", True, "ok", "test"),
                runtime.Capability("git", True, "ok", "test"),
                runtime.Capability("worktree", True, "ok", "test"),
            )
        )
        with (
            tempfile.TemporaryDirectory() as d,
            patch("keel.cli.runtime.detect", return_value=fake_report),
        ):
            rc, out, _ = run(
                [
                    "work-block",
                    str(PROJECTS / "example-flutter.yaml"),
                    "--queue",
                    "priority",
                    "--max",
                    "3",
                    "--target",
                    "daytime block",
                    "--root",
                    d,
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["result"]["target"], "queue priority (max 3) (daytime block)")

    def test_work_block_queue_selector_without_max(self):
        import tempfile

        fake_report = runtime.CapabilityReport(
            (
                runtime.Capability("shell", True, "ok", "test"),
                runtime.Capability("git", True, "ok", "test"),
                runtime.Capability("worktree", True, "ok", "test"),
            )
        )
        with (
            tempfile.TemporaryDirectory() as d,
            patch("keel.cli.runtime.detect", return_value=fake_report),
        ):
            rc, out, _ = run(
                [
                    "work-block",
                    str(PROJECTS / "example-flutter.yaml"),
                    "--queue",
                    "priority",
                    "--root",
                    d,
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["result"]["target"], "queue priority")

    def test_regression_json_contract_surfaces_scan_policy_and_issue_consent(self):
        import tempfile

        fake_report = runtime.CapabilityReport(
            (
                runtime.Capability("git", True, "ok", "test"),
                runtime.Capability("worktree", True, "ok", "test"),
                runtime.Capability("gh", False, "missing", "test"),
                runtime.Capability("gh-auth", False, "missing", "test"),
                runtime.Capability("github-mcp", True, "ok", "test"),
            )
        )
        with (
            tempfile.TemporaryDirectory() as d,
            patch("keel.cli.runtime.detect", return_value=fake_report),
        ):
            rc, out, _ = run(
                [
                    "regression",
                    str(PROJECTS / "example-flutter.yaml"),
                    "--root",
                    d,
                    "--scope",
                    "changed",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["contract"]["command"], "regression")
        self.assertEqual(data["contract"]["workflow_profile"]["profile"], "scan-and-file")
        self.assertIn("scan_contract", data["contract"])
        self.assertIn("worktree", data["contract"]["required_capabilities"])
        self.assertEqual(data["contract"]["operator_consent"]["status"], "not-required-dry-run")
        self.assertEqual(data["result"]["target"], "scope changed")
        self.assertEqual(data["result"]["scan"]["areas"][0]["name"], "backend")
        self.assertTrue(data["result"]["scan"]["regression"]["scan_target"]["read_only_worktree"])
        self.assertFalse(data["result"]["execution"]["writes_issues"])

    def test_review_all_day_json_contract_preserves_title_prefix_and_scope(self):
        import tempfile

        fake_report = runtime.CapabilityReport(
            (
                runtime.Capability("git", True, "ok", "test"),
                runtime.Capability("gh", False, "missing", "test"),
                runtime.Capability("gh-auth", False, "missing", "test"),
                runtime.Capability("github-mcp", True, "ok", "test"),
            )
        )
        with (
            tempfile.TemporaryDirectory() as d,
            patch("keel.cli.runtime.detect", return_value=fake_report),
        ):
            rc, out, _ = run(
                [
                    "review-all-day",
                    str(PROJECTS / "example-flutter.yaml"),
                    "7",
                    "--root",
                    d,
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["contract"]["command"], "review-all-day")
        self.assertEqual(data["contract"]["workflow_profile"]["profile"], "time-window-scan")
        self.assertEqual(data["result"]["target"], "7 day scan")
        self.assertEqual(
            data["result"]["scan"]["review_all_day"]["issue_creation"]["title_prefix"],
            "[review-all-day] ",
        )
        self.assertEqual(
            data["result"]["scan"]["review_all_day"]["span"][
                "n_days_argument_covers_calendar_days"
            ],
            "N+1",
        )
        self.assertFalse(data["result"]["execution"]["pushes"])

    def test_scan_commands_do_not_inherit_project_mutation_requirements(self):
        p = _write_raw(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\nrepo: x\n"
            "gates: [build]\nknobs:\n  build_gate_cmd: 'true'\n"
            "  required_capabilities: [release-publish]\n"
            "policy_pack:\n  name: x\n  scan:\n"
            "    areas:\n      core: ['src/**']\n"
        )
        fake_report = runtime.CapabilityReport(
            (
                runtime.Capability("git", True, "ok", "test"),
                runtime.Capability("worktree", True, "ok", "test"),
            )
        )
        with patch("keel.cli.runtime.detect", return_value=fake_report):
            rc, out, _ = run(["regression", p, "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertNotIn("release-publish", data["contract"]["required_capabilities"])
        self.assertIn("git", data["contract"]["required_capabilities"])

    def test_standalone_commands_reject_non_positive_targets(self):
        with self.assertRaises(SystemExit) as raised:
            run(["implement", _write_config("'true'"), "0"])
        self.assertEqual(raised.exception.code, 2)

    def test_implement_rejects_conflicting_live_and_dry_run_flags(self):
        rc, _, err = run(["implement", _write_config("'true'"), "76", "--dry-run", "--live"])
        self.assertEqual(rc, 1)
        self.assertIn("cannot be used together", err)

    def test_implement_missing_and_invalid_config_errors(self):
        rc, _, err = run(["implement", "/no/such.yaml", "76"])
        self.assertEqual(rc, 1)
        self.assertIn("no such config", err)

        rc, _, err = run(["implement", _write_raw("extends: keel\n"), "76"])
        self.assertEqual(rc, 1)
        self.assertIn("invalid keel config", err)

    def test_implement_reports_extension_and_gate_errors(self):
        import tempfile

        p = _write_raw(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\nrepo: x\n"
            "gates: [build]\nknobs:\n  build_gate_cmd: 'true'\n"
            "extensions:\n  tester: [missing.md]\nextensions_dir: .keel/extensions\n"
        )
        with tempfile.TemporaryDirectory() as d:
            rc, _, err = run(["implement", p, "76", "--root", d, "--dry-run", "--json"])
        self.assertEqual(rc, 0)
        self.assertIn("extension not loaded", err)

        p = _write_raw(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
            "repo: x\ngates: [bogus]\nknobs:\n  build_gate_cmd: 'true'\n"
        )
        rc, _, err = run(["implement", p, "76"])
        self.assertEqual(rc, 1)
        self.assertIn("unknown built-in gate", err)

    def test_implement_blocks_on_missing_required_capability_and_bad_scope(self):
        p = _write_raw(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\nrepo: x\n"
            "gates: [build]\nknobs:\n  build_gate_cmd: 'true'\n"
            "  required_capabilities: [release-publish]\n"
        )
        rc, _, err = run(["implement", p, "76"])
        self.assertEqual(rc, 1)
        self.assertIn("missing required", err)

        rc, _, err = run(
            ["implement", _write_config("'true'"), "76", "--live", "--approve-scope", "bogus"]
        )
        self.assertEqual(rc, 1)
        self.assertIn("unknown consent scope", err)

    def test_implement_human_output_and_missing_consent_message(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(
                ["implement", _write_config("'true'"), "76", "--root", d, "--delegate", "codex"]
            )
        self.assertEqual(rc, 0)
        self.assertIn("keel implement", out)
        self.assertIn("worktree", out)
        self.assertIn("delegate", out)
        self.assertIn("never in standalone implement", out)

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(["implement", _write_config("'true'"), "76", "--root", d])
        self.assertEqual(rc, 0)
        self.assertIn("keel implement", out)
        self.assertNotIn("delegate      :", out)

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(
                [
                    "implement",
                    _write_config("'true'"),
                    "76",
                    "--root",
                    d,
                    "--live",
                    "--approve-scope",
                    "filesystem,git,github",
                    "--target",
                    "extra context",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertIn("issue #76 (extra context)", out)
        self.assertIn("live preflight contract", out)

        with tempfile.TemporaryDirectory() as d:
            rc, _, err = run(["implement", _write_config("'true'"), "76", "--root", d, "--live"])
        self.assertEqual(rc, 1)
        self.assertIn("Missing approved scope", err)

    def test_ci_check_human_output_with_optional_degradation_and_target(self):
        import tempfile

        fake_report = runtime.CapabilityReport(
            (
                runtime.Capability("gh", False, "missing", "test"),
                runtime.Capability("gh-auth", False, "missing", "test"),
            )
        )
        with (
            tempfile.TemporaryDirectory() as d,
            patch("keel.cli.runtime.detect", return_value=fake_report),
        ):
            rc, out, _ = run(
                ["ci-check", _write_config("'true'"), "--root", d, "--target", "current branch"]
            )
        self.assertEqual(rc, 0)
        self.assertIn("keel ci-check", out)
        self.assertIn("current branch", out)
        self.assertIn("degraded opt.", out)
        self.assertIn("read-only", out)

    def test_morning_human_output_with_optional_degradation(self):
        import tempfile

        fake_report = runtime.CapabilityReport(
            (
                runtime.Capability("shell", False, "missing", "test"),
                runtime.Capability("gh", False, "missing", "test"),
                runtime.Capability("gh-auth", False, "missing", "test"),
            )
        )
        with (
            tempfile.TemporaryDirectory() as d,
            patch("keel.cli.runtime.detect", return_value=fake_report),
        ):
            rc, out, _ = run(["morning", str(PROJECTS / "example-flutter.yaml"), "--root", d])
        self.assertEqual(rc, 0)
        self.assertIn("keel morning", out)
        self.assertIn("reports", out)
        self.assertIn("health", out)
        self.assertIn("unavailable", out)
        self.assertIn("degraded opt.", out)

    def test_morning_human_output_without_unavailable_provider(self):
        import tempfile

        fake_report = runtime.CapabilityReport(
            (
                runtime.Capability("shell", True, "ok", "test"),
                runtime.Capability("gh", False, "missing", "test"),
                runtime.Capability("gh-auth", False, "missing", "test"),
            )
        )
        with (
            tempfile.TemporaryDirectory() as d,
            patch("keel.cli.runtime.detect", return_value=fake_report),
        ):
            rc, out, _ = run(["morning", str(PROJECTS / "example-flutter.yaml"), "--root", d])
        self.assertEqual(rc, 0)
        self.assertIn("health", out)
        self.assertNotIn("unavailable   :", out)

    def test_wrap_work_block_and_overnight_human_output(self):
        import tempfile

        fake_report = runtime.CapabilityReport(
            (
                runtime.Capability("shell", True, "ok", "test"),
                runtime.Capability("git", True, "ok", "test"),
                runtime.Capability("worktree", True, "ok", "test"),
                runtime.Capability("gh", False, "missing", "test"),
                runtime.Capability("gh-auth", False, "missing", "test"),
            )
        )
        with (
            tempfile.TemporaryDirectory() as d,
            patch("keel.cli.runtime.detect", return_value=fake_report),
        ):
            rc, wrap_out, _ = run(["wrap", str(PROJECTS / "example-flutter.yaml"), "--root", d])
            rc_work, work_out, _ = run(
                ["work-block", str(PROJECTS / "example-flutter.yaml"), "146", "--root", d]
            )
            rc2, overnight_out, _ = run(
                ["overnight", str(PROJECTS / "example-flutter.yaml"), "2", "--root", d]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(rc_work, 0)
        self.assertEqual(rc2, 0)
        self.assertIn("keel wrap", wrap_out)
        self.assertIn("linked required=True", wrap_out)
        self.assertIn("ready PR", wrap_out)
        self.assertIn("keel work-block", work_out)
        self.assertIn("ship per issue", work_out)
        self.assertIn("needs-input", work_out)
        self.assertIn("keel overnight", overnight_out)
        self.assertIn("mode source", overnight_out)
        self.assertIn("no-night-merge", overnight_out)

    def test_scan_human_output(self):
        import tempfile

        fake_report = runtime.CapabilityReport(
            (
                runtime.Capability("git", True, "ok", "test"),
                runtime.Capability("worktree", True, "ok", "test"),
                runtime.Capability("gh", False, "missing", "test"),
                runtime.Capability("gh-auth", False, "missing", "test"),
            )
        )
        with (
            tempfile.TemporaryDirectory() as d,
            patch("keel.cli.runtime.detect", return_value=fake_report),
        ):
            rc, out, _ = run(["regression", str(PROJECTS / "example-flutter.yaml"), "--root", d])
        self.assertEqual(rc, 0)
        self.assertIn("keel regression", out)
        self.assertIn("areas", out)
        self.assertIn("issues only after consent", out)

        with (
            tempfile.TemporaryDirectory() as d,
            patch("keel.cli.runtime.detect", return_value=fake_report),
        ):
            rc, review_out, _ = run(
                ["review-all-day", str(PROJECTS / "example-flutter.yaml"), "--root", d]
            )
        self.assertEqual(rc, 0)
        self.assertIn("keel review-all-day", review_out)
        self.assertIn("[review-all-day] ", review_out)

    def test_standalone_target_combines_days_and_scope_when_present(self):
        target = cli._standalone_target(
            Namespace(
                issue=None,
                pr=None,
                since=None,
                scope="changed",
                days=7,
                target=None,
                title=None,
                hours=None,
            )
        )
        self.assertEqual(target, "7 day scan (scope changed)")

    def test_standalone_human_output_for_unknown_adapter_profile_falls_through(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            args = Namespace(
                dry_run=True,
                live=False,
                standalone_command="custom-adapter",
                path=_write_config("'true'"),
                root=d,
                pr=None,
                approve_scope=[],
                operator=None,
                target="custom target",
                json=False,
                delegate=None,
            )
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cli._cmd_standalone(args)
        self.assertEqual(rc, 0)
        self.assertIn("keel custom-adapter", out.getvalue())
        self.assertIn("custom target", out.getvalue())


class TestCapabilities(unittest.TestCase):
    def test_prints_runtime_report(self):
        rc, out, _ = run(["capabilities", "--root", "."])
        self.assertEqual(rc, 0)
        self.assertIn("keel capabilities", out)
        self.assertIn("shell", out)

    def test_json_report(self):
        rc, out, _ = run(["capabilities", "--root", ".", "--json"])
        self.assertEqual(rc, 0)
        self.assertIn('"report"', out)
        self.assertIn('"github_transport"', out)
        self.assertIn('"capabilities"', out)

    def test_reports_mcp_transport_when_available(self):
        fake_report = runtime.CapabilityReport(
            (runtime.Capability("github-mcp", True, "ok", "test"),)
        )
        with patch("keel.cli.runtime.detect", return_value=fake_report):
            rc, out, _ = run(["capabilities"])
        self.assertEqual(rc, 0)
        self.assertIn("selected: mcp", out)
        self.assertIn("raw_actions_logs", out)

    def test_project_requirement_failure_returns_nonzero(self):
        p = _write_raw(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\nrepo: x\n"
            "knobs:\n  build_gate_cmd: 'true'\n"
            "  required_capabilities: [release-publish]\n"
        )
        rc, out, _ = run(["capabilities", "--project", p])
        self.assertEqual(rc, 1)
        self.assertIn("missing required", out)


class TestInit(unittest.TestCase):
    def test_scaffolds_and_validates(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "pubspec.yaml").write_text("name: app\n", encoding="utf-8")
            rc, out, _ = run(["init", "--root", d])
            self.assertEqual(rc, 0)
            self.assertIn("flutter", out)
            written = Path(d) / ".keel" / "project.yaml"
            self.assertTrue(written.exists())
            # the generated config must validate
            vrc, _, _ = run(["validate", str(written)])
            self.assertEqual(vrc, 0)

    def test_derive_owner_repo_reads_the_origin_remote_else_falls_back(self):
        from unittest.mock import patch

        root = Path("/tmp/some-checkout")
        with patch.object(cli.git, "remote_url", return_value="git@github.com:acme/widgets.git"):
            self.assertEqual(cli._derive_owner_repo(root), ("acme", "widgets"))
        # No remote, or a URL that names no pair: owner is None and repo is the directory name.
        with patch.object(cli.git, "remote_url", return_value=None):
            self.assertEqual(cli._derive_owner_repo(root), (None, "some-checkout"))
        with patch.object(cli.git, "remote_url", return_value="https://github.com/acme"):
            self.assertEqual(cli._derive_owner_repo(root), (None, "some-checkout"))

    def test_init_writes_owner_and_repo_from_the_remote(self):
        import tempfile
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "pyproject.toml").write_text("x", encoding="utf-8")
            url = "https://github.com/acme/widgets.git"
            with patch.object(cli.git, "remote_url", return_value=url):
                rc, out, _ = run(["init", "--root", d])
            self.assertEqual(rc, 0)
            import yaml

            written = (Path(d) / ".keel" / "project.yaml").read_text(encoding="utf-8")
            config = yaml.safe_load(written)
            self.assertEqual((config["owner"], config["repo"]), ("acme", "widgets"))
            vrc, _, _ = run(["validate", str(Path(d) / ".keel" / "project.yaml")])
            self.assertEqual(vrc, 0)

    def test_ask_returns_the_default_when_stdin_is_closed(self):
        # A --wizard run with no interactive input (piped, closed stdin, CI) used to crash
        # with an unhandled EOFError; _ask now takes the default, as an empty answer would.
        from unittest.mock import patch

        with patch("builtins.input", side_effect=EOFError):
            self.assertEqual(cli._ask("Base branch", "develop"), "develop")

    def test_init_scaffolds_the_detected_base_branch(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "pyproject.toml").write_text("x", encoding="utf-8")
            git = Path(d) / ".git"
            git.mkdir()
            (git / "HEAD").write_text("ref: refs/heads/develop\n", encoding="utf-8")
            rc, _, _ = run(["init", "--root", d])
            self.assertEqual(rc, 0)
            import yaml

            text = (Path(d) / ".keel" / "project.yaml").read_text(encoding="utf-8")
            self.assertEqual(yaml.safe_load(text)["base_branch"], "develop")

    def test_refuses_existing_without_force(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            keel = Path(d) / ".keel"
            keel.mkdir()
            (keel / "project.yaml").write_text("x", encoding="utf-8")
            rc, _, err = run(["init", "--root", d])
            self.assertEqual(rc, 1)
            self.assertIn("already exists", err)

    def test_force_overwrites(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            keel = Path(d) / ".keel"
            keel.mkdir()
            (keel / "project.yaml").write_text("old", encoding="utf-8")
            ext = keel / "extensions/local.md"
            ext.parent.mkdir()
            ext.write_text("extension\n", encoding="utf-8")
            rc, _, err = run(["init", "--root", d, "--force"])
            self.assertEqual(rc, 0)
            self.assertIn("extensions/ was not touched", err)
            self.assertIn("extends: keel", (keel / "project.yaml").read_text(encoding="utf-8"))
            self.assertEqual(ext.read_text(encoding="utf-8"), "extension\n")

    def test_wizard_mode(self):
        import tempfile
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "pyproject.toml").write_text("x", encoding="utf-8")
            # The trailing "" is the team step's quick-start answer (#1018).
            # "y" opens the merge-window pair, which is one decision now (#1082).
            answers = ["develop", "y", "Etc/GMT-3", "09:00-18:00", "explicit", "pytest", "", ""]
            with patch("builtins.input", side_effect=answers):
                rc, out, _ = run(["init", "--root", d, "--wizard"])
            self.assertEqual(rc, 0)
            written = (Path(d) / ".keel" / "project.yaml").read_text(encoding="utf-8")
            import yaml

            config = yaml.safe_load(written)
            self.assertEqual(config["base_branch"], "develop")
            self.assertEqual(config["merge_window"], "09:00-18:00")
            self.assertEqual(config["consent_mode"], "explicit")
            # validates
            vrc, _, _ = run(["validate", str(Path(d) / ".keel" / "project.yaml")])
            self.assertEqual(vrc, 0)

    def test_wizard_team_step_writes_knobs_team_and_reports_a_bad_answer(self):
        import tempfile
        from unittest.mock import patch as _patch

        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "pyproject.toml").write_text("x", encoding="utf-8")
            scripted = iter(
                [
                    "develop",
                    "y",
                    "Etc/GMT-3",
                    "09:00-18:00",
                    "explicit",
                    "pytest",
                    "",
                    "customize",
                    "codex",  # not on offer — reported, then the default stands
                ]
            )
            # Everything after that is an empty line: Enter accepts each default, and
            # the team step asks as many questions as the probe fixture warrants.
            with _patch("builtins.input", side_effect=lambda _p="": next(scripted, "")):
                rc, _, err = run(["init", "--root", d, "--wizard"])
            self.assertEqual(rc, 0, err)
            self.assertIn("is not on offer here", err)
            written = (Path(d) / ".keel" / "project.yaml").read_text(encoding="utf-8")
            self.assertIn("  team:", written)
            self.assertIn('"1":', written)
            vrc, _, verr = run(["validate", str(Path(d) / ".keel" / "project.yaml")])
            self.assertEqual(vrc, 0, verr)

    def test_wizard_rejects_invalid_consent_mode_before_write(self):
        import tempfile
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "pyproject.toml").write_text("x", encoding="utf-8")
            answers = ["develop", "y", "Etc/GMT-3", "09:00-18:00", "maybe", "pytest", "", ""]
            with patch("builtins.input", side_effect=answers):
                rc, _, err = run(["init", "--root", d, "--wizard"])
            self.assertEqual(rc, 1)
            self.assertIn("unknown consent mode", err)
            self.assertFalse((Path(d) / ".keel" / "project.yaml").exists())

    def test_auto_mode(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "Cargo.toml").write_text("[package]\nname = 'demo'\n", encoding="utf-8")
            git_dir = Path(d) / ".git"
            git_dir.mkdir()
            (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            rc, out, err = run(["init", "--root", d, "--auto"])
            self.assertEqual(rc, 0, err)
            self.assertIn("keel init --auto", out)
            self.assertIn("stack        : rust (rust)", out)
            self.assertIn("build gate   : cargo test", out)
            self.assertIn("lint gate    : cargo clippy", out)
            vrc, _, _ = run(["validate", str(Path(d) / ".keel" / "project.yaml")])
            self.assertEqual(vrc, 0)

    def test_auto_mode_generic_stack(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, err = run(["init", "--root", d, "--auto"])
            self.assertEqual(rc, 0, err)
            self.assertIn("keel init --auto", out)
            self.assertIn("stack        : generic (generic)", out)
            self.assertNotIn("lint gate", out)
            vrc, _, _ = run(["validate", str(Path(d) / ".keel" / "project.yaml")])
            self.assertEqual(vrc, 0)


class TestSetup(unittest.TestCase):
    def test_scaffolds_installs_validates_and_plans(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
            rc, out, err = run(["setup", "--root", d])
            self.assertEqual(rc, 0, err)
            self.assertIn("keel setup", out)
            self.assertIn("detected stack: python", out)
            self.assertIn("validate     : OK", out)
            self.assertIn("plan         :", out)
            self.assertTrue((Path(d) / ".keel/project.yaml").exists())
            self.assertTrue((Path(d) / ".claude/commands/keel/ship.md").exists())
            self.assertTrue((Path(d) / ".agents/skills/keel-ship/SKILL.md").exists())
            # A fresh setup scaffolds the runtime gitignore and reports it.
            self.assertIn("gitignore    : scaffolded", out)
            self.assertTrue((Path(d) / ".keel/.gitignore").exists())

    def test_existing_runtime_gitignore_is_not_reported_again(self):
        import tempfile

        from keel import workspace

        with tempfile.TemporaryDirectory() as d:
            keel = Path(d) / ".keel"
            keel.mkdir()
            # Pre-seed a complete runtime gitignore so setup leaves it untouched.
            workspace.ensure_runtime_gitignore(keel)
            rc, out, err = run(["setup", "--root", d, "--adapter-target", "claude"])
            self.assertEqual(rc, 0, err)
            self.assertNotIn("gitignore    :", out)

    def test_reuses_existing_config_without_force(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / ".keel/project.yaml"
            target.parent.mkdir()
            text = (
                "extends: keel\ncore_version: '^0.6'\nrepo: existing\nbase_branch: develop\n"
                "knobs:\n  build_gate_cmd: 'true'\n"
            )
            target.write_text(text, encoding="utf-8")
            rc, out, err = run(["setup", "--root", d, "--adapter-target", "claude"])
            self.assertEqual(rc, 0, err)
            self.assertIn("using existing", out)
            self.assertIn("extensions   : preserved", out)
            self.assertEqual(target.read_text(encoding="utf-8"), text)
            self.assertTrue((Path(d) / ".claude/commands/keel/ship.md").exists())
            self.assertFalse((Path(d) / ".agents/skills/keel-ship/SKILL.md").exists())

    def test_force_overwrites_config_and_adapters(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / ".keel/project.yaml"
            target.parent.mkdir()
            target.write_text("old", encoding="utf-8")
            ext = Path(d) / ".keel/extensions/local.md"
            ext.parent.mkdir()
            ext.write_text("extension\n", encoding="utf-8")
            adapter = Path(d) / ".claude/commands/keel/ship.md"
            adapter.parent.mkdir(parents=True)
            adapter.write_text("old", encoding="utf-8")
            rc, out, err = run(["setup", "--root", d, "--adapter-target", "claude", "--force"])
            self.assertEqual(rc, 0, err)
            self.assertIn("overwrote", out)
            self.assertIn("extensions   : preserved", out)
            self.assertIn(".keel/extensions/ will not be touched", err)
            self.assertIn("extends: keel", target.read_text(encoding="utf-8"))
            self.assertEqual(ext.read_text(encoding="utf-8"), "extension\n")
            self.assertIn("keel-generated", adapter.read_text(encoding="utf-8"))

    def test_wizard_mode(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "pyproject.toml").write_text("x", encoding="utf-8")
            # The trailing "" is the team step's quick-start answer (#1018).
            # "y" opens the merge-window pair, which is one decision now (#1082).
            answers = ["develop", "y", "Etc/GMT-3", "09:00-18:00", "explicit", "pytest", "", ""]
            with patch("builtins.input", side_effect=answers):
                rc, out, err = run(["setup", "--root", d, "--wizard"])
            self.assertEqual(rc, 0, err)
            self.assertIn("keel setup wizard", out)
            written = (Path(d) / ".keel/project.yaml").read_text(encoding="utf-8")
            import yaml

            config = yaml.safe_load(written)
            self.assertEqual(config["base_branch"], "develop")
            self.assertEqual(config["merge_window"], "09:00-18:00")
            self.assertEqual(config["consent_mode"], "explicit")

    def test_wizard_rejects_invalid_consent_mode_before_setup_write(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "pyproject.toml").write_text("x", encoding="utf-8")
            answers = ["develop", "y", "Etc/GMT-3", "09:00-18:00", "maybe", "pytest", "", ""]
            with patch("builtins.input", side_effect=answers):
                rc, _, err = run(["setup", "--root", d, "--wizard"])
            self.assertEqual(rc, 1)
            self.assertIn("unknown consent mode", err)
            self.assertFalse((Path(d) / ".keel" / "project.yaml").exists())

    def test_invalid_existing_config_fails_validation(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / ".keel/project.yaml"
            target.parent.mkdir()
            target.write_text("extends: keel\n", encoding="utf-8")
            rc, out, err = run(["setup", "--root", d, "--adapter-target", "claude"])
            self.assertEqual(rc, 1)
            self.assertIn("using existing", out)
            self.assertIn("validate     : failed", err)


class TestShipHotfix(unittest.TestCase):
    def _cfg(self):
        return _write_raw(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\nrepo: x\n"
            "timezone: Europe/Istanbul\nmerge_window: '07:00-01:30'\n"
            "merge_window_mode: pause\ngates: [build]\nknobs:\n  build_gate_cmd: 'true'\n"
        )

    def _cfg_freeze(self):
        return _write_raw(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\nrepo: x\n"
            "timezone: Europe/Istanbul\nmerge_window: '07:00-01:30'\n"
            "merge_window_mode: freeze\ngates: [build]\nknobs:\n  build_gate_cmd: 'true'\n"
        )

    def _ship(self, config, *extra, closed):
        import tempfile

        # Spy on the window predicate rather than the wall clock: this fixes the verdict
        # *and* captures the (timezone, merge_window) the CLI actually wired into
        # `ship.assess`, so blanking either config value fails the test (#633).
        with (
            tempfile.TemporaryDirectory() as d,
            patch("keel.ship.is_merge_open", return_value=not closed) as spy,
        ):
            rc, out, _ = run(["ship", config, "--root", d, "--json", *extra])
        self.assertEqual(spy.call_args.args, ("Europe/Istanbul", "07:00-01:30"))
        return rc, json.loads(out)["result"]["assessment"]

    def test_pause_mode_halts_outside_the_window(self):
        _, open_run = self._ship(self._cfg(), closed=False)
        _, closed_run = self._ship(self._cfg(), closed=True)
        self.assertTrue(open_run["window_open"])
        self.assertFalse(open_run["halted"])
        self.assertFalse(closed_run["window_open"])
        self.assertTrue(closed_run["halted"])  # `pause` halts the pipeline

    def test_freeze_mode_blocks_the_merge_without_halting(self):
        _, closed_run = self._ship(self._cfg_freeze(), closed=True)
        self.assertFalse(closed_run["window_open"])
        self.assertFalse(closed_run["halted"])  # `freeze` only gates the merge
        self.assertEqual(closed_run["merge"]["action"], "defer")

    def test_hotfix_bypasses_a_closed_window(self):
        rc, assessed = self._ship(self._cfg(), "--hotfix", closed=True)
        self.assertEqual(rc, 0)
        self.assertFalse(assessed["window_open"])
        self.assertFalse(assessed["halted"])  # a blocker is not paused
        self.assertEqual(assessed["merge"]["action"], "merge")
        self.assertTrue(assessed["bypassed_window"])

    def test_hotfix_flag_runs(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(["ship", self._cfg(), "--root", d, "--hotfix"])
        # decision depends on the wall-clock window, but the flag must be accepted
        self.assertIn("keel ship", out)
        self.assertIn("DECISION", out.upper())


class TestRunIdMarkerRoundTrip(unittest.TestCase):
    """The marker must make a comment findable *and* leave closure fidelity intact.

    Those two requirements used to be mutually exclusive: `post-comment` matches on
    marker + run-id, but `evidence-verify` compares the posted closure body against the
    canonical render, so any run-id in the body failed fidelity. The fix splits them —
    the transport stamps, `evidence` strips — and it is the *interaction* that matters,
    so that is what this pins.
    """

    RECORD = {
        "run_id": "ship-123",
        "actors": {},
        "pull_request": {"number": 7},
        "changes": {},
        "capture": {},
    }

    def _body(self):
        from keel import closure

        return closure.render_closure_comment(self.RECORD)

    def test_a_bare_closure_body_is_not_findable(self):
        # The defect: the canonical render writes "- **Run id:** <id>", which the
        # idempotency matcher does not recognise, so every resume posted a duplicate.
        self.assertFalse(cli._comment_has_run_id(self._body(), "ship-123:closure"))

    def test_the_stamped_body_is_both_findable_and_verbatim(self):
        from keel import evidence

        posted = cli._with_run_id_marker(self._body(), "ship-123:closure")

        self.assertTrue(cli._comment_has_run_id(posted, "ship-123:closure"))
        self.assertTrue(evidence.closure_body_matches_record(posted, self.RECORD))

    def test_stamping_twice_does_not_stack_markers(self):
        once = cli._with_run_id_marker(self._body(), "ship-123:closure")
        self.assertEqual(cli._with_run_id_marker(once, "ship-123:closure"), once)

    def test_no_run_id_leaves_the_body_untouched(self):
        self.assertEqual(cli._with_run_id_marker(self._body(), None), self._body())

    def test_the_strip_cannot_launder_text_past_the_fidelity_check(self):
        from keel import evidence

        # An HTML comment ends at its first `-->`, so trailing text renders visibly on
        # the page. A permissive strip would normalize the whole line away and let a
        # trusted author contradict the record while still comparing equal.
        smuggled = self._body() + (
            "\n<!-- keel.run-id: r1 --> **THIS PR WAS NOT ACTUALLY MERGED** -->\n"
        )
        self.assertFalse(evidence.closure_body_matches_record(smuggled, self.RECORD))


class TestGateResultFlag(unittest.TestCase):
    """`--gate-result` is the channel that makes a blocking agentic gate satisfiable.

    Without it, `command_gate_runner` reports every agentic gate `not_run`,
    `record_gates_passed` refuses the record for every head, and `keel merge` blocks
    forever with no way to record that the agent did dispatch the gate — a permanent
    merge block rather than a gate.
    """

    CFG = (
        "extends: keel\ncore_version: '^0.1'\nbase_branch: main\nrepo: x\n"
        "gates: [build]\nknobs:\n  build_gate_cmd: 'true'\n"
        "extensions:\n  pre-merge: [security-review.md]\n"
    )
    EXT = (
        "---\nid: security-review\nslot: pre-merge\nkind: agentic\n"
        "on_fail: block\nagent: inherit\n---\nReview the diff.\n"
    )

    def _root(self, stack):
        import tempfile

        d = stack.enter_context(tempfile.TemporaryDirectory())
        ext = Path(d) / ".keel" / "extensions"
        ext.mkdir(parents=True)
        (ext / "security-review.md").write_text(self.EXT, encoding="utf-8")
        return d

    def _ship(self, *extra):
        with contextlib.ExitStack() as stack:
            d = self._root(stack)
            rc, out, err = run(["ship", _write_raw(self.CFG), "--root", d, *extra])
        return rc, out, err

    def test_an_undispatched_blocking_gate_blocks_and_says_why(self):
        rc, out, _ = self._ship()
        self.assertEqual(rc, 1)
        self.assertIn("gate security-review NOT-RUN", out)
        self.assertIn("required gate(s) not run: security-review", out)
        self.assertIn("--gate-result", out)

    def test_a_recorded_pass_clears_it(self):
        rc, out, _ = self._ship("--gate-result", "security-review=pass")
        self.assertEqual(rc, 0)
        self.assertIn("gate security-review ok", out)
        self.assertIn("MERGE — clear to merge", out)

    def test_a_recorded_failure_blocks_on_findings(self):
        rc, out, _ = self._ship("--gate-result", "security-review=fail")
        self.assertEqual(rc, 1)
        self.assertIn("gate security-review FAIL", out)
        # The reason names the gate: "blocking findings present" alone left the
        # operator to guess which finding, from where (#1007).
        self.assertIn("BLOCK — blocking findings from gate(s): security-review", out)

    def test_a_result_for_a_gate_keel_executed_is_refused(self):
        # The flag records what keel *cannot* measure. Overriding what it did measure
        # would let a run whose gates failed certify a merge.
        cfg = (
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\nrepo: x\n"
            "gates: [build]\nknobs:\n  build_gate_cmd: 'false'\n"
        )
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, _, err = run(["ship", _write_raw(cfg), "--root", d, "--gate-result", "build=pass"])
        self.assertEqual(rc, 1)
        self.assertIn("cannot override a gate keel executed: build", err)

    def test_a_result_for_an_unplanned_gate_is_refused(self):
        rc, _, err = self._ship("--gate-result", "no-such-gate=pass")
        self.assertEqual(rc, 1)
        self.assertIn("names no planned gate: no-such-gate", err)

    def test_argument_shape_is_validated(self):
        for bad in ("noequals", "=pass", "gate=maybe", "gate="):
            with self.subTest(value=bad):
                with self.assertRaises(cli.argparse.ArgumentTypeError):
                    cli._gate_result_arg(bad)

    def test_verdict_is_case_insensitive_and_trimmed(self):
        self.assertEqual(cli._gate_result_arg(" gate = PASS "), ("gate", "pass"))


class TestGateStatusLabel(unittest.TestCase):
    """`NOT-RUN` must never render as `ok` — that is what made an undispatched
    blocking review gate read as green on the operator's screen (#626)."""

    def _label(self, **kw):
        from keel.gates import GateOutcome

        return cli._gate_status(GateOutcome("g", kw.pop("ok", True), **kw))

    def test_labels(self):
        self.assertEqual(self._label(), "ok")
        self.assertEqual(self._label(ok=False), "FAIL")
        self.assertEqual(self._label(ok=False, timed_out=True), "TIMEOUT")
        self.assertEqual(self._label(not_run=True), "NOT-RUN")

    def test_not_run_wins_over_ok(self):
        # An undispatched gate carries ok=True so a soft gate does not spuriously fail
        # the run; the label must still say nobody ran it.
        self.assertEqual(self._label(ok=True, not_run=True), "NOT-RUN")


class TestGateTimeoutWiring(unittest.TestCase):
    """`knobs.gate_timeout_s` reaches `_gate_runner` from both commands that build one.

    `plan_gates` already resolves a timeout onto every command spec, and
    `command_gate_runner` prefers `spec.timeout`, so this kwarg is defence in depth for a
    spec built outside the planner — real, but unreachable from the CLI today, which is
    why deleting it stayed green under mutation (#633). Pinned so the redundancy cannot
    quietly become *wrong*.
    """

    CFG = (
        "extends: keel\ncore_version: '^0.1'\nbase_branch: main\nrepo: x\n"
        "gates: [build]\nknobs:\n  build_gate_cmd: 'true'\n  gate_timeout_s: 47\n"
    )

    def _timeout_seen(self, command):
        import tempfile

        real = cli._gate_runner
        with (
            tempfile.TemporaryDirectory() as d,
            patch("keel.cli._gate_runner", side_effect=real) as spy,
            patch("keel.git.changed_files", return_value=[]),
            patch("keel.git.diff", return_value=""),
        ):
            run([command, _write_raw(self.CFG), "--root", d])
        return spy.call_args.kwargs["timeout"]

    def test_run_gates_passes_the_configured_budget(self):
        self.assertEqual(self._timeout_seen("run-gates"), 47)

    def test_ship_passes_the_configured_budget(self):
        self.assertEqual(self._timeout_seen("ship"), 47)


class TestGateRunner(unittest.TestCase):
    def test_command_branch_runs(self):
        from keel.gates import GateSpec

        run_gate = cli._gate_runner(".", "")
        ok, _, timed_out, not_run = run_gate(
            GateSpec("build", "command", "test", "block", run="true")
        )
        self.assertTrue(ok)
        self.assertFalse(timed_out)
        self.assertFalse(not_run)  # a command gate really did execute

    def test_project_timeout_is_threaded_to_specs_without_their_own(self):
        # plan_gates resolves a timeout onto every command spec, so this fallback is
        # only reachable for a spec built elsewhere — pin it, or the wiring is dead code
        # that nothing would notice being deleted or set to the wrong value.
        from keel.gates import GateSpec

        run_gate = cli._gate_runner(".", "", timeout=1)
        ok, findings, timed_out, not_run = run_gate(
            GateSpec("build", "command", "test", "block", run=_SLOW_CMD, timeout=None)
        )
        self.assertFalse(ok)
        self.assertTrue(timed_out)
        self.assertFalse(not_run)
        self.assertIn("timed out after 1s", findings[0].message)

    def test_jury_budget_reaches_run_gate_from_the_spec(self):
        # plan_gates resolves knobs.jury_timeout_s onto the jury spec; this pins that the
        # runner passes it on. Without it the knob can be made inert (or wired to
        # gate_timeout_s) and the whole suite stays green — the dead-plumbing class #622
        # was caught on.
        from keel.gates import GateSpec

        run_gate = cli._gate_runner(".", "a diff")
        with patch("keel.jury.run_gate", return_value=(True, [], False)) as spy:
            run_gate(GateSpec("jury", "builtin", "test", "block", timeout=4242))
        self.assertEqual(spy.call_args.kwargs["timeout"], 4242)

    def test_jury_budget_falls_back_when_the_spec_carries_none(self):
        from keel.gates import GateSpec

        run_gate = cli._gate_runner(".", "a diff")
        with patch("keel.jury.run_gate", return_value=(True, [], False)) as spy:
            run_gate(GateSpec("jury", "builtin", "test", "block", timeout=None))
        self.assertEqual(spy.call_args.kwargs["timeout"], model.DEFAULT_JURY_TIMEOUT_S)

    def test_jury_branch_noop_without_diff(self):
        from keel.gates import GateSpec

        run_gate = cli._gate_runner(".", "")  # empty diff -> the jury judges nothing
        ok, findings, timed_out, not_run, skipped = run_gate(
            GateSpec("jury", "builtin", "test", "block")
        )
        self.assertEqual((ok, timed_out, not_run), (True, False, False))
        # Reported as skipped, never as a clean pass (#1369).
        self.assertIs(skipped, True)
        self.assertEqual([f.source for f in findings], ["jury:not-run"])

    JURY_CFG = (
        "extends: keel\ncore_version: '^0.1'\nbase_branch: main\nrepo: x\n"
        "gates: [build, jury]\nknobs:\n  build_gate_cmd: 'true'\n"
    )

    def test_run_gates_with_jury_gate(self):
        import tempfile

        p = _write_raw(self.JURY_CFG)
        with (
            tempfile.TemporaryDirectory() as d,
            patch("keel.git.diff", return_value=""),
        ):  # readable, empty -> jury no-op
            rc, out, _ = run(["run-gates", p, "--root", d])
        self.assertEqual(rc, 0)
        self.assertIn("jury", out)

    def test_run_gates_blocks_when_the_diff_cannot_be_read(self):
        # A non-git root makes `git diff` fail, so there is no diff to review. That is
        # not "nothing to review": passing would drop the review gate out of the merge
        # decision silently (#628). Gating mode must fail closed.
        import tempfile

        p = _write_raw(self.JURY_CFG)
        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(["run-gates", p, "--root", d])
        self.assertEqual(rc, 1)
        self.assertIn("BLOCKED", out)
        self.assertIn("could not be read", out)


class TestInstallAdapter(unittest.TestCase):
    def test_installs_claude_commands(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(["install-adapter", "claude", "--root", d])
            self.assertEqual(rc, 0)
            self.assertIn("/keel:", out)
            self.assertTrue((Path(d) / ".claude/commands/keel/ship.md").exists())

    def test_installs_skills(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(["install-adapter", "skills", "--root", d])
            self.assertEqual(rc, 0)
            self.assertIn("keel-<command>", out)
            self.assertTrue((Path(d) / ".agents/skills/keel-ship/SKILL.md").exists())

    def test_unknown_target(self):
        rc, _, err = run(["install-adapter", "codex"])
        self.assertEqual(rc, 1)
        self.assertIn("unknown target", err)

    def test_force_reinstall(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            run(["install-adapter", "claude", "--root", d])
            rc, out, _ = run(["install-adapter", "claude", "--root", d, "--force"])
            self.assertEqual(rc, 0)
            self.assertIn("installed", out)

    def test_second_run_skips(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            run(["install-adapter", "claude", "--root", d])
            rc, out, _ = run(["install-adapter", "claude", "--root", d])  # no --force
            self.assertEqual(rc, 0)
            self.assertIn("skipped", out)

    def test_install_all_surfaces(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(["install-adapter", "all", "--root", d])
            self.assertEqual(rc, 0)
            self.assertIn("/keel:", out)
            self.assertTrue((Path(d) / ".claude/commands/keel/ship.md").exists())
            self.assertTrue((Path(d) / ".agents/skills/keel-ship/SKILL.md").exists())

    def test_adapter_status_and_update_adapter(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            run(["install-adapter", "all", "--root", d])
            ship = Path(d) / ".claude/commands/keel/ship.md"
            ship.unlink()

            rc, out, _ = run(["adapter-status", "all", "--root", d])
            self.assertEqual(rc, 0)
            self.assertIn("missing", out)
            self.assertIn("ship.md", out)

            rc, out, _ = run(["update-adapter", "all", "--root", d, "--dry-run"])
            self.assertEqual(rc, 0)
            self.assertIn("would-update", out)
            self.assertIn("dry-run: no adapter files were written", out)
            self.assertFalse(ship.exists())

            rc, out, _ = run(["update-adapter", "all", "--root", d])
            self.assertEqual(rc, 0)
            self.assertIn("updated", out)
            self.assertTrue(ship.exists())

    def test_installs_plugin_command_files(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(["install-adapter", "plugin", "--root", d])
            self.assertEqual(rc, 0)
            self.assertIn("plugin command file(s) written", out)
            self.assertIn("/plugin install keel", out)
            self.assertTrue((Path(d) / "commands" / "ship.md").exists())
            # second run is a no-op (idempotent generator).
            rc, out, _ = run(["install-adapter", "plugin", "--root", d])
            self.assertEqual(rc, 0)
            self.assertIn("0 plugin command file(s) written", out)

    def test_installs_the_site_argument_surface(self):
        import tempfile

        from keel import install

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(["install-adapter", "site", "--root", d])
            self.assertEqual(rc, 0)
            self.assertIn("1 site file(s) written", out)
            self.assertIn(install.SITE_PARAMS_PATH, out)
            self.assertTrue((Path(d) / install.SITE_PARAMS_PATH).exists())
            # second run is a no-op (idempotent generator).
            rc, out, _ = run(["install-adapter", "site", "--root", d])
            self.assertEqual(rc, 0)
            self.assertIn("0 site file(s) written", out)

    def test_install_adapter_unknown_target_lists_plugin_and_site(self):
        rc, _, err = run(["install-adapter", "codex"])
        self.assertEqual(rc, 1)
        self.assertIn("unknown target", err)
        self.assertIn("plugin", err)
        self.assertIn("site", err)

    def test_adapter_status_unknown_target(self):
        rc, _, err = run(["adapter-status", "codex"])
        self.assertEqual(rc, 1)
        self.assertIn("unknown target", err)

    def test_update_adapter_unknown_target(self):
        rc, _, err = run(["update-adapter", "codex"])
        self.assertEqual(rc, 1)
        self.assertIn("unknown target", err)

    def test_sync_alias_updates_generated_adapters(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            run(["install-adapter", "all", "--root", d])
            ship = Path(d) / ".claude/commands/keel/ship.md"
            ship.unlink()

            rc, out, _ = run(["sync", "--root", d, "--dry-run"])
            self.assertEqual(rc, 0)
            self.assertIn("not upgraded by sync", out)
            self.assertIn("would-update", out)
            self.assertIn("dry-run: no adapter files were written", out)
            self.assertIn("keel validate .keel/project.yaml --root .", out)
            self.assertIn("keel plan .keel/project.yaml --root .", out)
            self.assertFalse(ship.exists())

            rc, out, _ = run(["sync", "--root", d, "--target", "claude"])
            self.assertEqual(rc, 0)
            self.assertIn("updated", out)
            self.assertTrue(ship.exists())

    def test_sync_failure_does_not_print_next_steps(self):
        out, err = io.StringIO(), io.StringIO()
        args = Namespace(target="codex", root=".", dry_run=False)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli._cmd_sync(args)
        self.assertEqual(rc, 1)
        self.assertIn("not upgraded by sync", out.getvalue())
        self.assertNotIn("keel validate", out.getvalue())
        self.assertIn("unknown target", err.getvalue())


class TestAdapterStatusOrphans(unittest.TestCase):
    def _seed_orphans(self, d):
        root = Path(d)
        install.install_all(root)
        # class (a): a stale-marker skill for a removed command.
        stale = root / ".agents/skills/keel-ship-v2"
        stale.mkdir(parents=True)
        ship = (install.ADAPTERS / "ship.md").read_text(encoding="utf-8")
        (stale / "SKILL.md").write_text(
            install._with_marker("skills", "ship-v2", ship, ship), encoding="utf-8"
        )
        # class (b): a marker-less plugin command body.
        (root / "commands").mkdir(exist_ok=True)
        (root / "commands" / "mystery.md").write_text("# mystery\n", encoding="utf-8")
        return root

    def test_reports_stale_marker_orphan_by_default(self):
        with tempfile.TemporaryDirectory() as d:
            self._seed_orphans(d)
            rc, out, _ = run(["adapter-status", "all", "--root", d])
            self.assertEqual(rc, 0)
            self.assertIn("orphan", out)
            self.assertIn("ship-v2", out)
            # marker-less surface stays silent without the opt-in flag.
            self.assertNotIn("mystery.md", out)
            self.assertIn("--include-unmanaged", out)

    def test_include_unmanaged_flag_reports_marker_less(self):
        with tempfile.TemporaryDirectory() as d:
            self._seed_orphans(d)
            rc, out, _ = run(["adapter-status", "all", "--root", d, "--include-unmanaged"])
            self.assertEqual(rc, 0)
            self.assertIn("unmanaged", out)
            self.assertIn("mystery.md", out)
            self.assertIn("advisory only", out)
            self.assertNotIn("pass --include-unmanaged", out)

    def test_json_output_includes_orphans(self):
        with tempfile.TemporaryDirectory() as d:
            self._seed_orphans(d)
            rc, out, _ = run(
                ["adapter-status", "all", "--root", d, "--include-unmanaged", "--json"]
            )
            self.assertEqual(rc, 0)
            payload = json.loads(out)
            self.assertIn("adapters", payload)
            self.assertIn("orphans", payload)
            cats = {o["category"] for o in payload["orphans"]}
            self.assertEqual(cats, {"orphan", "unmanaged"})

    def test_clean_project_reports_no_orphans(self):
        with tempfile.TemporaryDirectory() as d:
            install.install_all(Path(d))
            rc, out, _ = run(["adapter-status", "all", "--root", d, "--include-unmanaged"])
            self.assertEqual(rc, 0)
            self.assertNotIn("orphan", out)
            self.assertNotIn("unmanaged", out)

    def test_declared_project_only_command_not_flagged(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            install.install_all(root)
            (root / "commands").mkdir(exist_ok=True)
            (root / "commands" / "house-rules.md").write_text("# house\n", encoding="utf-8")
            keel_dir = root / ".keel"
            keel_dir.mkdir()
            (keel_dir / "project.yaml").write_text(
                "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
                "repo: tmp\ngates: [build]\nknobs:\n  build_gate_cmd: 'true'\n"
                "policy_pack:\n  name: tmp\n"
                "  project_commands:\n"
                "    house-rules:\n      command: .keel/commands/house-rules\n",
                encoding="utf-8",
            )
            rc, out, _ = run(["adapter-status", "all", "--root", d, "--include-unmanaged"])
            self.assertEqual(rc, 0)
            self.assertNotIn("house-rules.md", out)

    def test_project_only_invalid_config_is_fail_soft(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            install.install_all(root)
            (root / "commands").mkdir(exist_ok=True)
            (root / "commands" / "mystery.md").write_text("# mystery\n", encoding="utf-8")
            keel_dir = root / ".keel"
            keel_dir.mkdir()
            # parses as YAML but fails schema validation → ConfigError → fail-soft.
            (keel_dir / "project.yaml").write_text("not_a_keel: config\n", encoding="utf-8")
            rc, out, _ = run(["adapter-status", "all", "--root", d, "--include-unmanaged"])
            self.assertEqual(rc, 0)
            # invalid config → empty project-only set, so the marker-less file still surfaces.
            self.assertIn("mystery.md", out)

    def test_sync_prints_orphan_heads_up(self):
        with tempfile.TemporaryDirectory() as d:
            self._seed_orphans(d)
            rc, out, _ = run(["sync", "--root", d])
            self.assertEqual(rc, 0)
            self.assertIn("run keel adapter-status for details", out)

    def test_sync_clean_project_has_no_heads_up(self):
        with tempfile.TemporaryDirectory() as d:
            install.install_all(Path(d))
            rc, out, _ = run(["sync", "--root", d])
            self.assertEqual(rc, 0)
            self.assertNotIn("run keel adapter-status for details", out)


class TestInstallLegacyWrappers(unittest.TestCase):
    def test_installs_selected_legacy_wrapper(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, err = run(
                [
                    "install-legacy-wrappers",
                    "all",
                    "--root",
                    d,
                    "--command",
                    "ship=ship",
                ]
            )
            self.assertEqual(rc, 0, err)
            self.assertIn("legacy wrapper", out)
            self.assertTrue((Path(d) / ".claude/commands/ship.md").exists())
            self.assertTrue((Path(d) / ".agents/skills/source-command-ship/SKILL.md").exists())

    def test_rejects_unknown_legacy_target(self):
        rc, _, err = run(["install-legacy-wrappers", "codex", "--command", "ship=ship"])
        self.assertEqual(rc, 1)
        self.assertIn("unknown target", err)

    def test_legacy_mapping_parser_rejects_malformed_values(self):
        with self.assertRaisesRegex(Exception, "use LEGACY=KEEL"):
            cli._parse_legacy_mapping("ship")
        with self.assertRaisesRegex(Exception, "must be non-empty"):
            cli._parse_legacy_mapping("ship=")

    def test_rejects_non_ready_mapping_from_parity_matrix(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            matrix = Path(d) / "matrix.md"
            matrix.write_text(
                "| Legacy command | Keel command | Status |\n"
                "|---|---|---|\n"
                "| `ship` | `/keel:ship` | `in-progress` |\n",
                encoding="utf-8",
            )
            rc, _, err = run(
                [
                    "install-legacy-wrappers",
                    "claude",
                    "--root",
                    d,
                    "--parity-matrix",
                    str(matrix),
                    "--command",
                    "ship=ship",
                ]
            )
            self.assertEqual(rc, 1)
            self.assertIn("not parity-ready", err)

    def test_missing_parity_matrix_is_a_blocker(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, _, err = run(
                [
                    "install-legacy-wrappers",
                    "claude",
                    "--root",
                    d,
                    "--parity-matrix",
                    str(Path(d) / "missing.md"),
                    "--command",
                    "ship=ship",
                ]
            )
            self.assertEqual(rc, 1)
            self.assertIn("parity matrix not found", err)


class TestParser(unittest.TestCase):
    def test_subcommands_present(self):
        parser = cli.build_parser()
        # argparse stores subparser choices on the subparsers action.
        actions = [a for a in parser._actions if a.dest == "command"]
        self.assertTrue(actions)
        self.assertGreaterEqual(
            set(actions[0].choices),
            {
                "version",
                "validate",
                "plan",
                "run-gates",
                "window",
                "ship",
                "claim",
                "release",
                "merge",
                "worktree-remove",
                "implement",
                "ci-check",
                "morning",
                "capabilities",
                "wrap",
                "overnight",
                "init",
                "setup",
                "install-adapter",
                "adapter-status",
                "update-adapter",
                "sync",
                "project-commands",
                "install-legacy-wrappers",
                "post-comment",
            },
        )
        # ship-v2 was removed in favour of the ship --compound profile flag.
        self.assertNotIn("ship-v2", set(actions[0].choices))


class TestPostComment(unittest.TestCase):
    def test_post_comment_reports_missing_and_invalid_config(self):
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            f.write("extends: keel\n")
            bad_config = f.name
        self.addCleanup(os.unlink, bad_config)
        body = _body_file("<!-- keel.issue-update.v1 -->\n")

        rc_missing, _, err_missing = run(
            [
                "post-comment",
                "missing.yaml",
                "--target",
                "issue:1",
                "--artifact",
                "issue-update",
                "--body-file",
                body,
            ]
        )
        rc_bad, _, err_bad = run(
            [
                "post-comment",
                bad_config,
                "--target",
                "issue:1",
                "--artifact",
                "issue-update",
                "--body-file",
                body,
            ]
        )

        self.assertEqual(rc_missing, 1)
        self.assertIn("no such config", err_missing)
        self.assertEqual(rc_bad, 1)
        self.assertIn("missing required", err_bad)

    def test_post_comment_accepts_the_ship_provenance_artifact(self):
        # The renderer and the post-comment marker map must agree, or the sanctioned
        # write path refuses the artifact the run is required to post (#1013).
        body = _body_file(
            artifacts.render_ship_provenance(
                run_id="RUN-1013",
                issue=1013,
                head_sha=SHA_HEAD,
                implementer_attribution=agents.attribution("agy", "gemini-3.8-flash-high"),
            )
        )
        with (
            patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
            patch("keel.cli.run_argv", side_effect=lambda argv, **_kw: _proc("[]")),
        ):
            rc, out, err = run(
                [
                    "post-comment",
                    str(PROJECTS / "keel.yaml"),
                    "--target",
                    "pr:2652",
                    "--artifact",
                    "ship-provenance",
                    "--body-file",
                    body,
                    "--dry-run",
                    "--json",
                ]
            )

        self.assertEqual(rc, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["artifact"], "ship-provenance")
        self.assertEqual(payload["marker"], evidence.SHIP_PROVENANCE_MARKER)

    def test_post_comment_rejects_a_ship_provenance_body_without_its_marker(self):
        body = _body_file("run-id: RUN-1013\nagent-label: agent:agy\n")
        rc, _, err = run(
            [
                "post-comment",
                str(PROJECTS / "keel.yaml"),
                "--target",
                "pr:2652",
                "--artifact",
                "ship-provenance",
                "--body-file",
                body,
            ]
        )

        self.assertEqual(rc, 1)
        self.assertIn("keel.ship-provenance.v1", err)

    def test_body_file_fixtures_are_written_as_utf8(self):
        """The fixture must come back as the text it went in as, decoded as UTF-8.

        Asserted the way the rest of this suite compares file content — decoded
        text, never raw bytes. A byte-for-byte assertion also pins the *line
        endings*, which is a different question and one Windows answers
        differently: a text-mode write translates "\n" to "\r\n" whatever the
        encoding. The CLI is unaffected because its text-mode read translates
        them back, so pinning them here only manufactures a platform failure.

        What does matter is the encoding, so that is pinned separately below and
        newline-agnostically: the em dash must be UTF-8's three-byte sequence and
        never cp1252's single 0x97 — the byte that broke the Windows jobs.
        """
        body = artifacts.render_ship_provenance(
            run_id="RUN-1013",
            issue=1013,
            head_sha=SHA_HEAD,
            implementer_attribution=agents.attribution("agy", "gemini-3.8-flash-high"),
        )
        self.assertIn("\u2014", body)  # an em dash, i.e. the fixture is a real test
        path = Path(_body_file(body))

        self.assertEqual(path.read_text(encoding="utf-8"), body)
        raw = path.read_bytes()
        self.assertIn("\u2014".encode(), raw)
        self.assertNotIn(b"\x97", raw)

    def test_post_comment_rejects_a_body_file_that_is_not_utf8(self):
        # An operator whose shell wrote the rendered body in the locale encoding used
        # to get a bare UnicodeDecodeError traceback out of keel; the marker check
        # below never ran. Report it the way every other unreadable body is reported.
        path = Path(_TMP.name) / f"cp1252-{next(_TMP_COUNTER)}.md"
        path.write_bytes(
            artifacts.render_ship_provenance(
                run_id="RUN-1013",
                issue=1013,
                head_sha=SHA_HEAD,
                implementer_attribution=agents.attribution("agy", "gemini-3.8-flash-high"),
            ).encode("cp1252")
        )
        rc, _, err = run(
            [
                "post-comment",
                str(PROJECTS / "keel.yaml"),
                "--target",
                "pr:2652",
                "--artifact",
                "ship-provenance",
                "--body-file",
                str(path),
            ]
        )

        self.assertEqual(rc, 1)
        self.assertIn("is not valid UTF-8", err)

    def test_post_comment_rejects_invalid_target_and_unreadable_body(self):
        body = _body_file("<!-- keel.issue-update.v1 -->\n")
        rc_target, _, err_target = run(
            [
                "post-comment",
                str(PROJECTS / "keel.yaml"),
                "--target",
                "comment:1",
                "--artifact",
                "issue-update",
                "--body-file",
                body,
            ]
        )
        rc_body, _, err_body = run(
            [
                "post-comment",
                str(PROJECTS / "keel.yaml"),
                "--target",
                "issue:1",
                "--artifact",
                "issue-update",
                "--body-file",
                "/tmp/keel-missing-body.md",
            ]
        )

        self.assertEqual(rc_target, 1)
        self.assertIn("issue:<number> or pr:<number>", err_target)
        self.assertEqual(rc_body, 1)
        self.assertIn("cannot read --body-file", err_body)

    def test_post_comment_rejects_missing_marker(self):
        body = _body_file("## Missing marker\n")
        rc, _, err = run(
            [
                "post-comment",
                str(PROJECTS / "keel.yaml"),
                "--target",
                "issue:247",
                "--artifact",
                "issue-update",
                "--body-file",
                body,
            ]
        )
        self.assertEqual(rc, 1)
        self.assertIn("must contain marker", err)
        self.assertIn("keel.issue-update.v1", err)

    def test_post_comment_rejects_literal_body_file_placeholder(self):
        body = _body_file("@/tmp/report.md <!-- keel.issue-update.v1 -->")
        rc, _, err = run(
            [
                "post-comment",
                str(PROJECTS / "keel.yaml"),
                "--target",
                "issue:247",
                "--artifact",
                "issue-update",
                "--body-file",
                body,
            ]
        )
        self.assertEqual(rc, 1)
        self.assertIn("literal @/path", err)

    def test_post_comment_blocks_missing_capability_and_missing_owner_repo(self):
        body = _body_file("<!-- keel.issue-update.v1 -->\n")
        missing_report = runtime.CapabilityReport(
            (
                runtime.Capability("gh", False, "missing", "test"),
                runtime.Capability("gh-auth", False, "missing", "test"),
            )
        )
        with patch("keel.cli.runtime.detect", return_value=missing_report):
            rc_cap, _, err_cap = run(
                [
                    "post-comment",
                    str(PROJECTS / "keel.yaml"),
                    "--target",
                    "issue:1",
                    "--artifact",
                    "issue-update",
                    "--body-file",
                    body,
                ]
            )

        config = _write_raw(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
            "repo: tmp\ngates: [build]\nknobs:\n  build_gate_cmd: 'true'\n"
        )
        with patch("keel.cli.runtime.detect", return_value=_merge_capability_report()):
            rc_owner, _, err_owner = run(
                [
                    "post-comment",
                    config,
                    "--target",
                    "issue:1",
                    "--artifact",
                    "issue-update",
                    "--body-file",
                    body,
                ]
            )

        self.assertEqual(rc_cap, 1)
        self.assertIn("missing required", err_cap)
        self.assertEqual(rc_owner, 1)
        self.assertIn("must define owner and repo", err_owner)

    def test_post_comment_reports_comment_list_failure(self):
        body = _body_file("<!-- keel.issue-update.v1 -->\n")

        def failing_list(argv, **_kwargs):
            if argv[:4] == ["gh", "api", "--paginate", "--slurp"]:
                return _proc("rate limited", ok=False)
            return _proc(f"unexpected {argv}", ok=False)

        with (
            patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
            patch("keel.cli.run_argv", side_effect=failing_list),
        ):
            rc, _, err = run(
                [
                    "post-comment",
                    str(PROJECTS / "keel.yaml"),
                    "--target",
                    "issue:247",
                    "--artifact",
                    "issue-update",
                    "--body-file",
                    body,
                ]
            )
        self.assertEqual(rc, 1)
        self.assertIn("rate limited", err)

    def test_post_comment_posts_marked_body_via_selected_transport(self):
        calls: list[list[str]] = []

        def fake_run(argv, **_kwargs):
            calls.append(argv)
            if argv[:4] == ["gh", "api", "--paginate", "--slurp"]:
                return _proc("[]")
            if argv[:3] == ["gh", "api", "repos/berkayturanci/keel/issues/247/comments"]:
                self.assertIn("-F", argv)
                body_arg = next(item for item in argv if item.startswith("body="))
                self.assertIn("keel.issue-update.v1", body_arg)
                self.assertNotIn("--body", argv)
                return _proc(
                    json.dumps(
                        {
                            "id": 42,
                            "html_url": "https://github.example/comment/42",
                        }
                    )
                )
            return _proc(f"unexpected {argv}", ok=False)

        body = _body_file("<!-- keel.issue-update.v1 -->\n\nrun-id: abc\n")
        with (
            patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
            patch("keel.cli.run_argv", side_effect=fake_run),
            patch("keel.github.run_argv", side_effect=fake_run),
        ):
            rc, out, err = run(
                [
                    "post-comment",
                    str(PROJECTS / "keel.yaml"),
                    "--target",
                    "issue:247",
                    "--artifact",
                    "issue-update",
                    "--body-file",
                    body,
                    "--json",
                ]
            )

        self.assertEqual((rc, err), (0, ""))
        data = json.loads(out)
        self.assertEqual(data["action"], "posted")
        self.assertEqual(data["transport"], "gh")
        self.assertEqual(data["comment_id"], 42)
        self.assertTrue(calls)

    def test_post_comment_reports_mutation_failure_and_non_json_success(self):
        body = _body_file("<!-- keel.issue-update.v1 -->\n")

        def failing_post(argv, **_kwargs):
            if argv[:4] == ["gh", "api", "--paginate", "--slurp"]:
                return _proc("[]")
            return _proc("", ok=False)

        with (
            patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
            patch("keel.cli.run_argv", side_effect=failing_post),
            patch("keel.github.run_argv", side_effect=failing_post),
        ):
            rc_fail, _, err_fail = run(
                [
                    "post-comment",
                    str(PROJECTS / "keel.yaml"),
                    "--target",
                    "issue:247",
                    "--artifact",
                    "issue-update",
                    "--body-file",
                    body,
                ]
            )

        def text_post(argv, **_kwargs):
            if argv[:4] == ["gh", "api", "--paginate", "--slurp"]:
                return _proc("[]")
            return _proc("created")

        with (
            patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
            patch("keel.cli.run_argv", side_effect=text_post),
            patch("keel.github.run_argv", side_effect=text_post),
        ):
            rc_text, out_text, err_text = run(
                [
                    "post-comment",
                    str(PROJECTS / "keel.yaml"),
                    "--target",
                    "issue:247",
                    "--artifact",
                    "issue-update",
                    "--body-file",
                    body,
                    "--json",
                ]
            )

        def list_response_post(argv, **_kwargs):
            if argv[:4] == ["gh", "api", "--paginate", "--slurp"]:
                return _proc("[]")
            return _proc("[]")

        with (
            patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
            patch("keel.cli.run_argv", side_effect=list_response_post),
            patch("keel.github.run_argv", side_effect=list_response_post),
        ):
            rc_list, out_list, err_list = run(
                [
                    "post-comment",
                    str(PROJECTS / "keel.yaml"),
                    "--target",
                    "issue:247",
                    "--artifact",
                    "issue-update",
                    "--body-file",
                    body,
                    "--json",
                ]
            )

        self.assertEqual(rc_fail, 1)
        self.assertIn("gh comment mutation failed", err_fail)
        self.assertEqual((rc_text, err_text), (0, ""))
        self.assertEqual(json.loads(out_text)["action"], "posted")
        self.assertEqual((rc_list, err_list), (0, ""))
        self.assertEqual(json.loads(out_list)["action"], "posted")

    def test_post_comment_edits_existing_same_run_comment(self):
        existing = [
            {
                "id": 99,
                "body": "<!-- keel.closure-comment.v1 -->\nrun-id: run-1\nold",
            }
        ]
        calls: list[list[str]] = []

        def fake_run(argv, **_kwargs):
            calls.append(argv)
            if argv[:4] == ["gh", "api", "--paginate", "--slurp"]:
                return _proc(json.dumps([existing]))
            if argv[:3] == ["gh", "api", "repos/berkayturanci/keel/issues/comments/99"]:
                self.assertIn("PATCH", argv)
                return _proc(json.dumps({"id": 99}))
            return _proc(f"unexpected {argv}", ok=False)

        body = _body_file("<!-- keel.closure-comment.v1 -->\n\nrun-id: run-1\nnew\n")
        with (
            patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
            patch("keel.cli.run_argv", side_effect=fake_run),
            patch("keel.github.run_argv", side_effect=fake_run),
        ):
            rc, out, err = run(
                [
                    "post-comment",
                    str(PROJECTS / "keel.yaml"),
                    "--target",
                    "pr:123",
                    "--artifact",
                    "closure-comment",
                    "--body-file",
                    body,
                    "--run-id",
                    "run-1",
                    "--json",
                ]
            )

        self.assertEqual((rc, err), (0, ""))
        data = json.loads(out)
        self.assertEqual(data["action"], "edited")
        self.assertEqual(data["comment_id"], 99)

    def test_post_comment_dry_run_and_bad_existing_comment_id(self):
        body = _body_file("<!-- keel.closure-comment.v1 -->\n\nrun-id: run-1\n")
        existing = [{"id": "bad", "body": "<!-- keel.closure-comment.v1 -->\nrun-id: run-1"}]

        def fake_list(argv, **_kwargs):
            self.assertEqual(argv[:4], ["gh", "api", "--paginate", "--slurp"])
            return _proc(json.dumps([existing]))

        with (
            patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
            patch("keel.cli.run_argv", side_effect=fake_list),
        ):
            rc_dry, out_dry, err_dry = run(
                [
                    "post-comment",
                    str(PROJECTS / "keel.yaml"),
                    "--target",
                    "pr:123",
                    "--artifact",
                    "closure-comment",
                    "--body-file",
                    body,
                    "--run-id",
                    "run-1",
                    "--dry-run",
                ]
            )
            rc_bad, _, err_bad = run(
                [
                    "post-comment",
                    str(PROJECTS / "keel.yaml"),
                    "--target",
                    "pr:123",
                    "--artifact",
                    "closure-comment",
                    "--body-file",
                    body,
                    "--run-id",
                    "run-1",
                ]
            )

        self.assertEqual((rc_dry, err_dry), (0, ""))
        self.assertIn("keel post-comment", out_dry)
        self.assertIn("comment       : bad", out_dry)
        self.assertEqual(rc_bad, 1)
        self.assertIn("missing an integer id", err_bad)

    def test_post_comment_match_helpers_cover_skip_paths(self):
        comments = [
            {"id": 1, "body": ""},
            {"id": 2, "body": "<!-- keel.issue-update.v1 -->\nrun-id: other"},
            {"id": 3, "body": "<!-- keel.issue-update.v1 -->\n<!-- keel.run-id: abc -->"},
        ]
        self.assertIsNone(
            cli._find_comment_match(comments, marker="<!-- keel.issue-update.v1 -->", run_id=None)
        )
        match = cli._find_comment_match(
            comments, marker="<!-- keel.issue-update.v1 -->", run_id="abc"
        )
        self.assertEqual(match["id"], 3)
        payload = {"target": "raw", "artifact": "issue-update", "transport": "gh"}
        out, err = io.StringIO(), io.StringIO()
        args = Namespace(json=False)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli._finish_post_comment(args, payload, code=0)
        self.assertEqual(rc, 0)
        self.assertEqual(err.getvalue(), "")
        self.assertIn("raw", out.getvalue())


def _merge_capability_report():
    return runtime.CapabilityReport(
        (
            runtime.Capability("shell", True, "ok", "test"),
            runtime.Capability("git", True, "ok", "test"),
            runtime.Capability("worktree", True, "ok", "test"),
            runtime.Capability("gh", True, "ok", "test"),
            runtime.Capability("gh-auth", True, "ok", "test"),
        )
    )


def _body_file(text: str) -> str:
    """Write a rendered artifact body exactly as `keel post-comment` will read it.

    **`encoding="utf-8"` is load-bearing, not decoration.** `post-comment` reads
    `--body-file` with an explicit `encoding="utf-8"`, while `write_text` with no
    encoding uses the *locale* encoding — UTF-8 on Linux/macOS, cp1252 on a default
    Windows runner. Every body passed here used to be ASCII, so the two agreed by
    luck. The ship-provenance body carries an em dash, and the mismatch surfaced as
    `UnicodeDecodeError: 'utf-8' codec can't decode byte 0x97 in position 369` on all
    three Windows jobs — 0x97 being cp1252's em dash, at 359 bytes plus the 10 CRLF
    translations before it. Closure comments already carry `—`, `→`, `⚓`, so this was
    a live landmine rather than a new one.
    """
    path = Path(_TMP.name) / f"body-{next(_TMP_COUNTER)}.md"
    path.write_text(text, encoding="utf-8")
    return str(path)


def _merge_args(*, root: str | None = None, json_out: bool = False, dry_run: bool = False):
    argv = [
        "merge",
        str(PROJECTS / "keel.yaml"),
        "--root",
        root or str(REPO_ROOT),
        "--pr",
        "123",
        "--approve-scope",
        "filesystem,git,github",
        "--operator",
        "tester",
    ]
    if json_out:
        argv.append("--json")
    if dry_run:
        argv.append("--dry-run")
    return argv


def _json_result(payload: dict):
    return _proc(json.dumps(payload))


class TestGuardCommand(unittest.TestCase):
    def _cfg(self):
        return str(PROJECTS / "keel.yaml")

    def test_guard_reports_missing_and_invalid_config(self):
        rc_missing, _, err_missing = run(["guard", "/no/such.yaml"])
        self.assertEqual(rc_missing, 1)
        self.assertIn("no such config", err_missing)
        bad = _write_raw("repo: x\ngates: [bogus]\nknobs:\n  build_gate_cmd: 'true'\n")
        rc_bad, _, err_bad = run(["guard", bad])
        self.assertEqual(rc_bad, 1)
        self.assertIn("invalid keel config", err_bad)

    def test_guard_title_regex_matches(self):
        rc, out, _ = run(
            [
                "guard",
                self._cfg(),
                "--issue-title",
                "hotfix: patch boot loop",
                "--json",
            ]
        )
        payload = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertTrue(payload["is_blocker"])
        self.assertEqual(payload["matched"], ["blocker-title-regex"])

    def test_guard_label_matches_text_output(self):
        rc, out, _ = run(
            [
                "guard",
                self._cfg(),
                "--issue-title",
                "anything",
                "--issue-labels",
                "blocker,chore",
            ]
        )
        self.assertEqual(rc, 0)
        self.assertIn("BLOCKER", out)
        self.assertIn("blocker-label", out)

    def test_guard_no_match_text_output(self):
        rc, out, _ = run(["guard", self._cfg(), "--issue-title", "tidy docs"])
        self.assertEqual(rc, 0)
        self.assertIn("not a blocker", out)
        self.assertIn("(none)", out)

    def test_guard_live_issue_fetch(self):
        facts = _proc(
            json.dumps(
                {
                    "title": "security: token leak",
                    "labels": [{"name": "P0"}, {"name": "needs-fix"}],
                }
            )
        )
        with patch("keel.cli.github.issue_facts", return_value=facts):
            rc, out, _ = run(["guard", self._cfg(), "--issue", "42", "--json"])
        payload = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(payload["title"], "security: token leak")
        self.assertEqual(payload["matched"], ["blocker-title-regex"])

    def test_guard_live_fetch_failure_falls_back_to_args(self):
        with patch("keel.cli.github.issue_facts", return_value=_proc("offline", ok=False)):
            rc, out, _ = run(
                [
                    "guard",
                    self._cfg(),
                    "--issue",
                    "42",
                    "--issue-title",
                    "hotfix: x",
                    "--json",
                ]
            )
        payload = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(payload["title"], "hotfix: x")

    def test_guard_live_fetch_bad_json_falls_back(self):
        with patch("keel.cli.github.issue_facts", return_value=_proc("not-json")):
            rc, out, _ = run(
                [
                    "guard",
                    self._cfg(),
                    "--issue",
                    "42",
                    "--issue-title",
                    "hotfix: x",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["title"], "hotfix: x")

    def test_guard_live_fetch_non_dict_payload_falls_back(self):
        with patch("keel.cli.github.issue_facts", return_value=_proc("[]")):
            rc, out, _ = run(
                [
                    "guard",
                    self._cfg(),
                    "--issue",
                    "42",
                    "--issue-title",
                    "hotfix: x",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["title"], "hotfix: x")

    def test_guard_live_fetch_ignores_malformed_fields(self):
        facts = _proc(json.dumps({"title": 5, "labels": "nope"}))
        with patch("keel.cli.github.issue_facts", return_value=facts):
            rc, out, _ = run(
                [
                    "guard",
                    self._cfg(),
                    "--issue",
                    "42",
                    "--issue-title",
                    "hotfix: x",
                    "--json",
                ]
            )
        payload = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(payload["title"], "hotfix: x")
        self.assertEqual(payload["labels"], [])

    def test_guard_live_fetch_skips_malformed_labels(self):
        facts = _proc(
            json.dumps(
                {
                    "title": "tidy",
                    "labels": [{"name": "blocker"}, "junk", {"x": 1}],
                }
            )
        )
        with patch("keel.cli.github.issue_facts", return_value=facts):
            rc, out, _ = run(["guard", self._cfg(), "--issue", "42", "--json"])
        payload = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(payload["labels"], ["blocker"])

    def test_guard_invalid_blocker_rules(self):
        bad = _write_raw(
            "extends: keel\ncore_version: 1.0.0\nbase_branch: main\n"
            "knobs:\n  build_gate_cmd: 'true'\n"
            "policy_pack:\n  name: x\n  blocker_rules:\n"
            "    - id: bad\n      kind: title-regex\n      pattern: '('\n"
        )
        rc, _, err = run(["guard", bad, "--issue-title", "x"])
        self.assertEqual(rc, 1)
        self.assertIn("invalid blocker rules", err)


class TestGatherIssueFacts(unittest.TestCase):
    def _args(self, **kw):
        base = {"issue": None, "issue_title": None, "issue_labels": None, "root": "."}
        base.update(kw)
        return Namespace(**base)

    def test_authoritative_true_on_live_fetch(self):
        facts = _proc(
            json.dumps(
                {
                    "title": "security: leak",
                    "labels": [{"name": "P0"}],
                }
            )
        )
        with patch("keel.cli.github.issue_facts", return_value=facts):
            title, labels, authoritative = cli._gather_issue_facts(self._args(issue=42))
        self.assertEqual(title, "security: leak")
        self.assertEqual(labels, ("P0",))
        self.assertTrue(authoritative)

    def test_authoritative_false_without_issue(self):
        title, labels, authoritative = cli._gather_issue_facts(
            self._args(issue_title="hotfix: x", issue_labels="blocker")
        )
        self.assertEqual(title, "hotfix: x")
        self.assertEqual(labels, ("blocker",))
        self.assertFalse(authoritative)

    def test_authoritative_false_on_failed_fetch(self):
        with patch("keel.cli.github.issue_facts", return_value=_proc("offline", ok=False)):
            title, _labels, authoritative = cli._gather_issue_facts(
                self._args(issue=42, issue_title="hotfix: x")
            )
        self.assertEqual(title, "hotfix: x")
        self.assertFalse(authoritative)


class TestActivityCli(unittest.TestCase):
    def _cfg(self):
        return _write_config_with_checkpoint("'true'")

    def test_write_read_done_clear_cycle(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._cfg()
            rc, out, _ = run(
                [
                    "activity",
                    cfg_path,
                    "--root",
                    d,
                    "--write",
                    "--command",
                    "triage",
                    "--run-id",
                    "triage-2260",
                    "--phase",
                    "classify",
                    "--issue",
                    "2260",
                ]
            )
            self.assertEqual(rc, 0)
            self.assertIn("triage-2260", out)
            self.assertIn("running", out)

            rc, out, _ = run(["activity", cfg_path, "--root", d])
            self.assertEqual(rc, 0)
            self.assertIn("1 record(s)", out)

            rc, out, _ = run(
                ["activity", cfg_path, "--root", d, "--done", "--run-id", "triage-2260"]
            )
            self.assertEqual(rc, 0)
            self.assertIn("done", out)

            rc, out, _ = run(
                ["activity", cfg_path, "--root", d, "--clear", "--run-id", "triage-2260"]
            )
            self.assertEqual(rc, 0)
            self.assertIn("cleared", out)

            rc, out, _ = run(["activity", cfg_path, "--root", d])
            self.assertIn("0 record(s)", out)

    def test_json_output(self):
        import json as _json
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._cfg()
            run(
                [
                    "activity",
                    cfg_path,
                    "--root",
                    d,
                    "--write",
                    "--command",
                    "morning",
                    "--run-id",
                    "m1",
                    "--phase",
                    "config",
                ]
            )
            rc, out, _ = run(["activity", cfg_path, "--root", d, "--json"])
            self.assertEqual(rc, 0)
            payload = _json.loads(out)
            self.assertEqual(len(payload["activity"]), 1)
            self.assertFalse(payload["contract"]["touches_checkpoint"])

    def test_write_with_verdict(self):
        import json as _json
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._cfg()
            rc, _, _ = run(
                [
                    "activity",
                    cfg_path,
                    "--root",
                    d,
                    "--write",
                    "--command",
                    "ship",
                    "--run-id",
                    "s-1",
                    "--phase",
                    "s8",
                    "--verdict",
                    "pass",
                ]
            )
            self.assertEqual(rc, 0)
            rc, out, _ = run(["activity", cfg_path, "--root", d, "--json"])
            self.assertEqual(rc, 0)
            payload = _json.loads(out)
            self.assertEqual(payload["activity"][0]["verdict"], "pass")

    def test_done_missing_record(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, _, err = run(["activity", self._cfg(), "--root", d, "--done", "--run-id", "ghost"])
            self.assertEqual(rc, 1)
            self.assertIn("no activity record", err)

    def test_clear_nothing(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run(["activity", self._cfg(), "--root", d, "--clear", "--run-id", "ghost"])
            self.assertEqual(rc, 0)
            self.assertIn("nothing to clear", out)

    def test_bad_phase_is_friendly_error(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            rc, _, err = run(
                [
                    "activity",
                    self._cfg(),
                    "--root",
                    d,
                    "--write",
                    "--command",
                    "triage",
                    "--run-id",
                    "x",
                    "--phase",
                    "nope",
                ]
            )
            self.assertEqual(rc, 1)
            self.assertIn("not a triage flow phase", err)

    def test_missing_config(self):
        rc, _, err = run(["activity", "no-such.yaml", "--root", "."])
        self.assertEqual(rc, 1)
        self.assertIn("no such config", err)

    def test_invalid_config(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            bad = Path(d) / "bad.yaml"
            bad.write_text("extends: keel\n", encoding="utf-8")
            rc, _, err = run(["activity", str(bad), "--root", d])
            self.assertEqual(rc, 1)
            self.assertTrue(err.strip())

    def test_identity_flags_are_recorded_kept_and_host_detected(self):
        import tempfile

        base = ["--command", "triage", "--run-id", "t-1", "--phase", "classify"]
        with tempfile.TemporaryDirectory() as d, patch.dict("os.environ", {}, clear=False):
            os.environ.pop("CLAUDECODE", None)
            cfg_path = self._cfg()
            show = ["activity", cfg_path, "--root", d, "--json"]

            def stamp(*extra):
                return run(["activity", cfg_path, "--root", d, "--write", *base, *extra])

            def rec():
                return json.loads(run(show)[1])["activity"][0]

            def who(*names):
                return tuple(rec().get(n) for n in names)

            first = stamp("--agent", "claude", "--model", "opus", "--effort", "high")
            self.assertEqual(first[0], 0)
            self.assertEqual(who("agent", "model", "effort"), ("claude", "opus", "high"))
            self.assertNotIn("host", rec())  # no CLAUDECODE, no --host: unknown stays unset
            # A stamp naming neither agent nor model keeps them, and may change one field.
            stamp("--effort", "low")
            self.assertEqual(who("agent", "model", "effort"), ("claude", "opus", "low"))
            # A delegate's stamp replaces the whole identity: the old effort is dropped.
            stamp("--agent", "codex", "--model", "gpt-5")
            self.assertEqual((rec()["agent"], rec()["model"]), ("codex", "gpt-5"))
            self.assertNotIn("effort", rec())
            stamp("--model", "gpt-6")  # naming only the model drops the agent too
            self.assertNotIn("agent", rec())
            # The orchestrator re-stamps its own identity afterwards.
            stamp("--agent", "claude", "--model", "opus", "--effort", "high")
            self.assertEqual(who("agent", "model", "effort"), ("claude", "opus", "high"))
            rc, _, _ = run(["activity", cfg_path, "--root", d, "--done", "--run-id", "t-1"])
            self.assertEqual(rc, 0)
            self.assertEqual((rec()["status"], rec()["agent"]), ("done", "claude"))
            # Claude Code's own marker names the host; --host overrides it, and is then kept.
            os.environ["CLAUDECODE"] = "1"
            stamp()
            self.assertEqual(rec()["host"], "Claude Code")
            stamp("--host", "Codex")
            self.assertEqual(rec()["host"], "Codex")
            stamp()  # CLAUDECODE=1 must not overwrite a host the record already has
            self.assertEqual(rec()["host"], "Codex")
            # A bad value is refused, not written.
            rc, _, err = stamp("--agent", "a\nb")
            self.assertEqual(rc, 1)
            self.assertIn("control characters", err)
            rc, _, err = stamp("--agent", " padded")
            self.assertEqual(rc, 1)
            self.assertIn("whitespace", err)


class TestRenderReport(unittest.TestCase):
    def _payload(self, value):
        return _write_raw(json.dumps(value))

    def test_renders_coverage_to_stdout(self):
        path = self._payload(
            {
                "codename": "COVERAGE-9-T",
                "areas": [{"name": "core", "overall": {"base": 90.0, "head": 91.0}}],
            }
        )
        rc, out, _ = run(["render-report", "--kind", "coverage", "--payload", path])
        self.assertEqual(rc, 0)
        self.assertTrue(out.startswith("COVERAGE-9-T\n"))
        self.assertIn("<!-- keel.coverage-delta.v1 -->", out)

    def test_deps_audit_json_carries_kind_and_marker(self):
        path = self._payload({"codename": "DEPS-T", "ecosystems": [], "security_only": True})
        rc, out, _ = run(["render-report", "--kind", "deps-audit", "--payload", path, "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["kind"], "deps-audit")
        self.assertEqual(data["marker"], "keel.deps-audit.v1")
        self.assertIn("DEPS-T", data["body"])

    def test_flake_audit_renders(self):
        path = self._payload({"codename": "FLAKE-T", "new_flakes": []})
        rc, out, _ = run(["render-report", "--kind", "flake-audit", "--payload", path])
        self.assertEqual(rc, 0)
        self.assertIn("_no new flakes above threshold_", out)

    def test_scan_finding_renders_issue_body(self):
        path = self._payload(
            {"problem": "boom", "location": "a.py:1", "severity": "major", "source": "regression"}
        )
        rc, out, _ = run(["render-report", "--kind", "scan-finding", "--payload", path])
        self.assertEqual(rc, 0)
        self.assertIn("## Problem\n\nboom", out)
        self.assertIn("<!-- keel.scan-finding.v1 -->", out)

    def test_triage_audit_json_carries_marker(self):
        path = self._payload({"issue": 9, "role": "core", "tier": 2, "rationale": "core path"})
        rc, out, _ = run(["render-report", "--kind", "triage-audit", "--payload", path, "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["kind"], "triage-audit")
        self.assertEqual(data["marker"], "keel.triage-audit.v1")
        self.assertIn("keel triage — #9:", data["body"])

    def test_payload_must_be_object(self):
        path = self._payload(["not", "an", "object"])
        rc, _, err = run(["render-report", "--kind", "coverage", "--payload", path])
        self.assertEqual(rc, 1)
        self.assertIn("must be a JSON object", err)

    def test_missing_payload_file_errors(self):
        rc, _, err = run(
            ["render-report", "--kind", "coverage", "--payload", str(Path(_TMP.name) / "nope.json")]
        )
        self.assertEqual(rc, 1)
        self.assertIn("cannot read --payload", err)

    def test_invalid_json_errors(self):
        path = Path(_TMP.name) / f"bad-report-{next(_TMP_COUNTER)}.json"
        path.write_text("{not json", encoding="utf-8")
        rc, _, err = run(["render-report", "--kind", "coverage", "--payload", str(path)])
        self.assertEqual(rc, 1)
        self.assertIn("is not valid JSON", err)

    def test_mismatched_fields_error(self):
        path = self._payload({"areas": []})  # missing required codename
        rc, _, err = run(["render-report", "--kind", "coverage", "--payload", path])
        self.assertEqual(rc, 1)
        self.assertIn("does not match the coverage report fields", err)


class DelegateCommandTest(unittest.TestCase):
    """``keel delegate run|wait|status`` (#1012).

    The executor and the planner have their own suites; these tests cover the wiring —
    flag plumbing, the detach hand-off, and the exit codes an orchestrator branches on.
    """

    def _prompt(self, text="write the fix"):
        path = Path(_TMP.name) / f"brief-{next(_TMP_COUNTER)}.md"
        path.write_text(text, encoding="utf-8")
        return str(path)

    def test_a_relative_cwd_is_resolved_before_it_reaches_the_plan(self):
        """agy is *given* the directory as well as started in it (`--add-dir`, #1134),
        and a relative path means something different to a child already inside it. The
        planner is pure and cannot call `abspath` — it would read this process's working
        directory into a frozen document — so the CLI resolves it. Found by the gate
        review of #1134, whose planner tests all used absolute paths."""
        args = cli.build_parser().parse_args(
            [
                "delegate",
                "run",
                "--provider",
                "agy:gemini-3.8-flash-high",
                "--role",
                "implement",
                "--prompt-file",
                self._prompt(),
                "--cwd",
                "worktrees/foo",
                "--timeout",
                "60",
            ]
        )
        plan, failure = cli._delegate_plan(args)

        self.assertIsNone(failure)
        self.assertTrue(os.path.isabs(plan.cwd), plan.cwd)
        self.assertEqual(plan.cwd, os.path.abspath("worktrees/foo"))
        argv = list(plan.argv)
        self.assertEqual(argv[argv.index("--add-dir") + 1], plan.cwd)

    def test_an_absent_cwd_stays_absent(self):
        args = cli.build_parser().parse_args(
            [
                "delegate",
                "run",
                "--provider",
                "agy",
                "--role",
                "review",
                "--prompt-file",
                self._prompt(),
            ]
        )
        plan, _failure = cli._delegate_plan(args)

        self.assertIsNone(plan.cwd)
        self.assertNotIn("--add-dir", plan.argv)

    def test_a_run_prints_the_json_contract_and_exits_zero(self):
        result = CommandResult(True, 0, "the diff", stdout="the diff")
        with patch("keel.runner.run_argv", return_value=result) as ran:
            rc, out, _err = run(
                [
                    "delegate",
                    "run",
                    "--provider",
                    "codex:gpt-5.5",
                    "--role",
                    "implement",
                    "--prompt-file",
                    self._prompt(),
                    "--cwd",
                    "/work",
                    "--timeout",
                    "60",
                ]
            )
        self.assertEqual(rc, 0)
        document = json.loads(out)
        self.assertTrue(document["ok"])
        self.assertEqual(document["text"], "the diff")
        self.assertEqual(document["model"], "gpt-5.5")
        self.assertEqual(document["attribution"]["agent_label"], "agent:codex")
        argv, kwargs = ran.call_args[0][0], ran.call_args[1]
        self.assertEqual(argv[:2], ["codex", "exec"])
        # `abspath`, not the literal: `keel delegate run` resolves `--cwd` before
        # planning (#1134), and on Windows `/work` is root-relative to the current
        # drive — the same directory, spelled `D:\\work`. Asserting the literal made
        # this pass on two platforms and fail on the third.
        self.assertEqual(kwargs["cwd"], os.path.abspath("/work"))
        self.assertEqual(kwargs["timeout"], 60)

    def test_a_failing_run_exits_one_with_an_error_code_and_no_traceback(self):
        result = CommandResult(
            False, 127, "no such file: agy", stderr="no such file: agy", spawn_failed=True
        )
        with patch("keel.runner.run_argv", return_value=result):
            rc, out, _err = run(
                [
                    "delegate",
                    "run",
                    "--provider",
                    "agy",
                    "--role",
                    "review",
                    "--prompt-file",
                    self._prompt(),
                ]
            )
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(out)["error_code"], "missing-binary")

    def test_an_unknown_provider_is_a_json_failure_not_a_stack_trace(self):
        rc, out, _err = run(
            [
                "delegate",
                "run",
                "--provider",
                "nope",
                "--role",
                "review",
                "--prompt-file",
                self._prompt(),
            ]
        )
        self.assertEqual(rc, 1)
        document = json.loads(out)
        self.assertEqual(document["error_code"], "unknown-provider")
        self.assertIsNone(document["transport"])

    def test_a_project_profile_is_read_from_the_config(self):
        with tempfile.TemporaryDirectory() as root:
            config = Path(root) / "project.yaml"
            config.write_text(
                "extends: keel\n"
                "core_version: '^1.0'\n"
                "base_branch: main\n"
                "knobs:\n"
                "  build_gate_cmd: 'true'\n"
                "  delegate_profiles:\n"
                "    cursor:\n"
                "      vendor: cli\n"
                "      command: cursor-agent\n"
                "      args: ['-p', '--force']\n"
                "      review_args: ['-p']\n",
                encoding="utf-8",
            )
            result = CommandResult(True, 0, "verdict", stdout="verdict")
            with patch("keel.runner.run_argv", return_value=result) as ran:
                rc, out, _err = run(
                    [
                        "delegate",
                        "run",
                        "--provider",
                        "cursor",
                        "--role",
                        "review",
                        "--prompt-file",
                        self._prompt(),
                        "--project",
                        str(config),
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(ran.call_args[0][0], ["cursor-agent", "-p"])
            self.assertEqual(json.loads(out)["attribution"]["delegate_profile"], "cursor")

    def test_an_unreadable_project_config_still_resolves_the_builtins(self):
        result = CommandResult(True, 0, "ok", stdout="ok")
        with patch("keel.runner.run_argv", return_value=result):
            rc, _out, _err = run(
                [
                    "delegate",
                    "run",
                    "--provider",
                    "claude",
                    "--role",
                    "review",
                    "--prompt-file",
                    self._prompt(),
                    "--project",
                    "/no/such/project.yaml",
                ]
            )
        self.assertEqual(rc, 0)

    def test_detach_spawns_a_child_and_prints_the_state_record(self):
        with tempfile.TemporaryDirectory() as root:
            prompt = self._prompt()
            with patch("keel.delegaterun.subprocess.Popen") as popen:
                popen.return_value.pid = 9999
                rc, out, _err = run(
                    [
                        "delegate",
                        "run",
                        "--provider",
                        "claude",
                        "--role",
                        "implement",
                        "--prompt-file",
                        prompt,
                        "--root",
                        root,
                        "--run-id",
                        "r1",
                        "--detach",
                    ]
                )
            self.assertEqual(rc, 0)
            record = json.loads(out)
            self.assertEqual(record["status"], "running")
            self.assertEqual(record["pid"], 9999)
            child = record["argv"]
            self.assertEqual(child[:5], [sys.executable, "-m", "keel", "delegate", "run"])
            self.assertIn("--_child", child)
            self.assertIn("--run-id", child)
            # the flags the parent was given travel to the child
            self.assertIn(prompt, child)

    def test_detach_carries_the_optional_flags_to_the_child(self):
        with tempfile.TemporaryDirectory() as root:
            with patch("keel.delegaterun.subprocess.Popen") as popen:
                popen.return_value.pid = 1
                _rc, out, _err = run(
                    [
                        "delegate",
                        "run",
                        "--provider",
                        "agy",
                        "--role",
                        "review",
                        "--prompt-file",
                        self._prompt(),
                        "--root",
                        root,
                        "--run-id",
                        "r2",
                        "--cwd",
                        "/work",
                        "--effort",
                        "high",
                        "--model",
                        "gemini-3",
                        "--registry",
                        "/reg.yaml",
                        "--detach",
                    ]
                )
            child = json.loads(out)["argv"]
            for flag, value in (
                ("--cwd", "/work"),
                ("--effort", "high"),
                ("--model", "gemini-3"),
                ("--registry", "/reg.yaml"),
            ):
                self.assertEqual(child[child.index(flag) + 1], value)

    def test_detach_refuses_an_unsafe_run_id(self):
        with tempfile.TemporaryDirectory() as root:
            rc, out, _err = run(
                [
                    "delegate",
                    "run",
                    "--provider",
                    "claude",
                    "--role",
                    "review",
                    "--prompt-file",
                    self._prompt(),
                    "--root",
                    root,
                    "--run-id",
                    "../escape",
                    "--detach",
                ]
            )
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(out)["error_code"], "bad-run-id")

    def test_detach_reports_a_spawn_failure_and_exits_one(self):
        with tempfile.TemporaryDirectory() as root:
            with patch("keel.delegaterun.subprocess.Popen", side_effect=OSError("no python")):
                rc, out, _err = run(
                    [
                        "delegate",
                        "run",
                        "--provider",
                        "claude",
                        "--role",
                        "review",
                        "--prompt-file",
                        self._prompt(),
                        "--root",
                        root,
                        "--detach",
                    ]
                )
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(out)["result"]["error_code"], "spawn-failed")

    def _registry_file(self, body):
        path = Path(_TMP.name) / f"reg-{next(_TMP_COUNTER)}.yaml"
        path.write_text(body, encoding="utf-8")
        return str(path)

    def test_print_argv_shows_the_resolved_argv_and_runs_nothing(self):
        registry = self._registry_file(
            "providers:\n  grok:\n    transport: cli\n    command: cursor-agent\n"
            "    args: ['--trust']\n"
        )
        with patch("keel.runner.run_argv") as ran:
            rc, out, err = run(
                [
                    "delegate",
                    "run",
                    "--provider",
                    "grok",
                    "--role",
                    "implement",
                    "--prompt-file",
                    self._prompt(),
                    "--registry",
                    registry,
                    "--print-argv",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["argv"], ["cursor-agent", "--trust"])
        ran.assert_not_called()
        self.assertEqual(err, "")

    def test_run_accepts_inline_prompt_flag(self):
        rc, out, _err = run(
            [
                "delegate",
                "run",
                "--provider",
                "agy",
                "--role",
                "implement",
                "--prompt",
                "inline brief",
                "--print-argv",
            ]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["prompt"], "inline brief")

    def test_run_accepts_quota_wait_flag(self):
        rc, out, _err = run(
            [
                "delegate",
                "run",
                "--provider",
                "agy",
                "--role",
                "implement",
                "--prompt",
                "inline brief",
                "--quota-wait",
                "120",
                "--print-argv",
            ]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["quota_wait"], 120.0)

    def test_delegate_child_argv_carries_prompt_and_quota_wait(self):
        args = cli.build_parser().parse_args(
            [
                "delegate",
                "run",
                "--provider",
                "agy",
                "--role",
                "implement",
                "--prompt",
                "inline brief",
                "--quota-wait",
                "90",
            ]
        )
        child_argv = cli._delegate_child_argv(args, "run-123")
        self.assertIn("--prompt", child_argv)
        self.assertIn("inline brief", child_argv)
        self.assertIn("--quota-wait", child_argv)
        self.assertIn("90", child_argv)

    def test_run_shows_registry_warnings_and_shadowing_clashes_on_stderr(self):
        registry = self._registry_file(
            "providers:\n  grok:\n    transport: cli\n    command: cursor-agent\n    bogus: 1\n"
        )
        profile = Path(_TMP.name) / f"proj-{next(_TMP_COUNTER)}.yaml"
        profile.write_text(
            "extends: keel\ncore_version: '^1.0'\nbase_branch: main\n"
            "knobs:\n  build_gate_cmd: 'true'\n  delegate_profiles:\n"
            "    grok: {vendor: cli, command: cursor-agent}\n",
            encoding="utf-8",
        )
        rc, _out, err = run(
            [
                "delegate",
                "run",
                "--provider",
                "grok",
                "--role",
                "implement",
                "--prompt-file",
                self._prompt(),
                "--registry",
                registry,
                "--project",
                str(profile),
                "--print-argv",
            ]
        )
        self.assertEqual(rc, 0)
        self.assertIn("ignoring unknown field(s) bogus", err)
        self.assertIn("clashes with the project profile", err)

    def test_a_detached_plan_failure_is_recorded_and_stated_on_stderr(self):
        with tempfile.TemporaryDirectory() as root:
            rc, out, err = run(
                [
                    "delegate",
                    "run",
                    "--provider",
                    "nope",
                    "--role",
                    "review",
                    "--prompt-file",
                    self._prompt(),
                    "--root",
                    root,
                    "--detach",
                ]
            )
            doc = json.loads(out)
            self.assertEqual(rc, 1)
            self.assertEqual(doc["error_code"], "unknown-provider")
            self.assertTrue(doc["run_id"])
            self.assertIn("unknown-provider", err)
            rc2, out2, _ = run(["delegate", "status", "--root", root])
            self.assertIn(doc["run_id"], out2)
            self.assertIn("failed", out2)

    def test_a_child_plan_failure_writes_no_stderr_line_and_no_record(self):
        """A child plan failure prints no stderr line and writes no record (#1510): the parent
        already recorded the run; the child does neither."""
        with tempfile.TemporaryDirectory() as root:
            rc, out, err = run(
                [
                    "delegate",
                    "run",
                    "--provider",
                    "nope",
                    "--role",
                    "review",
                    "--prompt-file",
                    self._prompt(),
                    "--root",
                    root,
                    "--run-id",
                    "child-run",
                    "--_child",
                ]
            )
            self.assertEqual(rc, 1)
            self.assertEqual(json.loads(out)["error_code"], "unknown-provider")
            self.assertNotIn("keel: error:", err)
            _rc, status, _ = run(["delegate", "status", "--root", root])
            self.assertNotIn("child-run", status)

    def test_a_detached_plan_failure_with_a_bad_run_id_is_a_bad_run_id(self):
        with tempfile.TemporaryDirectory() as root:
            rc, out, err = run(
                [
                    "delegate",
                    "run",
                    "--provider",
                    "nope",
                    "--role",
                    "review",
                    "--prompt-file",
                    self._prompt(),
                    "--root",
                    root,
                    "--detach",
                    "--run-id",
                    "../x",
                ]
            )
            _rc, status, _ = run(["delegate", "status", "--root", root])
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(out)["error_code"], "bad-run-id")
        self.assertIn("keel: error: bad-run-id", err)
        self.assertNotIn("unknown-provider", err)
        self.assertIn("no delegate runs", status)

    def _print_argv_args(self, provider, root, *extra):
        return [
            "delegate", "run", "--provider", provider, "--role", "review",
            "--prompt-file", self._prompt(), "--root", root, "--print-argv", *extra,
        ]  # fmt: skip

    def test_print_argv_with_a_planning_failure_records_nothing_even_with_detach(self):
        with tempfile.TemporaryDirectory() as root:
            rc, out, err = run(self._print_argv_args("nope", root, "--detach"))
            _rc, status, _ = run(["delegate", "status", "--root", root])
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(out)["error_code"], "unknown-provider")
        self.assertNotIn("run_id", json.loads(out))
        self.assertIn("unknown-provider", err)
        self.assertIn("no delegate runs", status)

    def test_print_argv_wins_over_detach_and_spawns_nothing(self):
        with tempfile.TemporaryDirectory() as root:
            with patch("keel.delegaterun.subprocess.Popen") as popen:
                rc, out, _err = run(self._print_argv_args("claude", root, "--detach"))
            _rc, status, _ = run(["delegate", "status", "--root", root])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["provider"], "claude")
        popen.assert_not_called()
        self.assertIn("no delegate runs", status)

    def test_a_reused_run_id_does_not_keep_a_stale_pid_on_a_planning_failure(self):
        with tempfile.TemporaryDirectory() as root:
            cli.delegaterun.start_detached(
                [],
                root=root,
                run_id="again",
                _popen=lambda *a, **k: type("C", (), {"pid": 99999999})(),
            )
            cli.delegaterun.crashed_path(root, "again").write_text('{"reason": "old"}', "utf-8")
            rc, _out, _err = run(
                ["delegate", "run", "--provider", "nope", "--role", "review",
                 "--prompt-file", self._prompt(), "--root", root, "--detach",
                 "--run-id", "again"]
            )  # fmt: skip
            _rc, status, _ = run(["delegate", "status", "--root", root, "--json"])
        self.assertEqual(rc, 1)
        (record,) = json.loads(status)["runs"]
        self.assertEqual(record["status"], "done")
        self.assertIsNone(record["pid"])
        self.assertFalse(record["result"]["ok"])

    def test_the_child_writes_the_authoritative_state_that_wait_reads(self):
        with tempfile.TemporaryDirectory() as root:
            result = CommandResult(True, 0, "done", stdout="done")
            with patch("keel.runner.run_argv", return_value=result):
                rc, _out, _err = run(
                    [
                        "delegate",
                        "run",
                        "--provider",
                        "claude",
                        "--role",
                        "implement",
                        "--prompt-file",
                        self._prompt(),
                        "--root",
                        root,
                        "--run-id",
                        "r3",
                        "--_child",
                    ]
                )
            self.assertEqual(rc, 0)
            rc, out, _err = run(["delegate", "wait", "r3", "--root", root])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["text"], "done")

    def test_wait_on_an_unknown_run_id_fails_closed(self):
        with tempfile.TemporaryDirectory() as root:
            rc, out, _err = run(["delegate", "wait", "ghost", "--root", root])
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(out)["error_code"], "unknown-run")

    def test_wait_reports_a_timeout_against_a_still_running_child(self):
        with tempfile.TemporaryDirectory() as root:
            with patch("keel.delegaterun.subprocess.Popen") as popen:
                popen.return_value.pid = 7
                run(
                    [
                        "delegate",
                        "run",
                        "--provider",
                        "claude",
                        "--role",
                        "review",
                        "--prompt-file",
                        self._prompt(),
                        "--root",
                        root,
                        "--run-id",
                        "r4",
                        "--detach",
                    ]
                )
            # The fake pid is not a live process, so the liveness probe has to be held
            # open for this to be a test about the caller's --timeout.
            with (
                patch("keel.delegaterun.time.sleep"),
                patch("keel.delegaterun.process_is_alive", return_value=True),
            ):
                rc, out, _err = run(["delegate", "wait", "r4", "--root", root, "--timeout", "1"])
        self.assertEqual(rc, 1)
        document = json.loads(out)
        self.assertEqual(document["error_code"], "timeout")
        self.assertIn("r4", document["error"])

    def test_wait_reports_a_killed_child_as_lost_with_the_full_contract(self):
        with tempfile.TemporaryDirectory() as root:
            with patch("keel.delegaterun.subprocess.Popen") as popen:
                popen.return_value.pid = 424242
                run(
                    [
                        "delegate",
                        "run",
                        "--provider",
                        "claude",
                        "--role",
                        "review",
                        "--prompt-file",
                        self._prompt(),
                        "--root",
                        root,
                        "--run-id",
                        "r6",
                        "--timeout",
                        "30",
                        "--detach",
                    ]
                )
            with patch("keel.delegaterun.process_is_alive", return_value=False):
                rc, out, _err = run(["delegate", "wait", "r6", "--root", root])
        self.assertEqual(rc, 1)
        document = json.loads(out)
        self.assertEqual(document["error_code"], "lost")
        self.assertEqual(document["provider"], "claude")
        self.assertEqual(document["role"], "review")
        self.assertFalse(document["ok"])

    def test_the_detach_record_carries_the_runs_own_deadline(self):
        with tempfile.TemporaryDirectory() as root:
            with patch("keel.delegaterun.subprocess.Popen") as popen:
                popen.return_value.pid = 5
                _rc, out, _err = run(
                    [
                        "delegate",
                        "run",
                        "--provider",
                        "claude",
                        "--role",
                        "implement",
                        "--prompt-file",
                        self._prompt(),
                        "--root",
                        root,
                        "--run-id",
                        "r7",
                        "--timeout",
                        "900",
                        "--detach",
                    ]
                )
        record = json.loads(out)
        self.assertEqual(record["timeout"], 900)
        self.assertIsNotNone(record["deadline_at"])
        self.assertEqual(record["provider"], "claude")
        self.assertEqual(record["role"], "implement")

    def test_the_child_flag_requires_a_run_id_and_refuses_before_running(self):
        with patch("keel.runner.run_argv") as ran:
            rc, out, _err = run(
                [
                    "delegate",
                    "run",
                    "--provider",
                    "claude",
                    "--role",
                    "review",
                    "--prompt-file",
                    self._prompt(),
                    "--_child",
                ]
            )
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(out)["error_code"], "bad-run-id")
        # refused before the delegate was invoked, not after it had already been billed
        ran.assert_not_called()

    def test_a_review_run_reports_whether_anything_backs_read_only(self):
        result = CommandResult(True, 0, "verdict", stdout="verdict")
        with patch("keel.runner.run_argv", return_value=result):
            _rc, out, _err = run(
                [
                    "delegate",
                    "run",
                    "--provider",
                    "claude",
                    "--role",
                    "review",
                    "--prompt-file",
                    self._prompt(),
                ]
            )
        document = json.loads(out)
        self.assertTrue(document["read_only"])
        self.assertTrue(document["read_only_backed"])

    def test_wait_on_a_failed_run_prints_its_result_and_exits_one(self):
        with tempfile.TemporaryDirectory() as root:
            from keel import delegaterun

            delegaterun.finish_detached(root, "r5", {"ok": False, "error_code": "nonzero-exit"})
            rc, out, _err = run(["delegate", "wait", "r5", "--root", root])
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(out)["error_code"], "nonzero-exit")

    def test_status_lists_runs_as_a_table_and_as_json(self):
        with tempfile.TemporaryDirectory() as root:
            from keel import delegaterun

            with patch("keel.delegaterun.subprocess.Popen") as popen:
                popen.return_value.pid = 11
                delegaterun.start_detached([], root=root, run_id="alive")
            delegaterun.finish_detached(root, "gone", {"ok": True})
            delegaterun.finish_detached(root, "bad", {"ok": False})

            # `alive` has a fake pid, so status must be told the child is live or its
            # own reaping (correctly) marks it crashed.
            with patch("keel.delegaterun.process_is_alive", return_value=True):
                rc, out, _err = run(["delegate", "status", "--root", root])
            self.assertEqual(rc, 0)
            self.assertIn("alive  running", out)
            self.assertNotIn("crashed", out)
            self.assertIn("gone  done ok", out)
            self.assertIn("bad  done failed", out)

            with patch("keel.delegaterun.process_is_alive", return_value=True):
                rc, out, _err = run(["delegate", "status", "--root", root, "--json"])
            self.assertEqual(rc, 0)
            document = json.loads(out)
            self.assertEqual(document["total"], 3)
            self.assertEqual(
                Path(document["state_dir"]), Path(root) / ".keel" / "state" / "delegate"
            )

    def test_status_shows_a_crashed_run_with_its_error_code(self):
        with tempfile.TemporaryDirectory() as root:
            from keel import delegaterun

            with patch("keel.delegaterun.subprocess.Popen") as popen:
                popen.return_value.pid = 99
                delegaterun.start_detached([], root=root, run_id="ghost")
            with patch("keel.delegaterun.process_is_alive", return_value=False):
                delegaterun.wait(root, "ghost", _sleep=lambda _s: None)
            rc, out, _err = run(["delegate", "status", "--root", root])
        self.assertEqual(rc, 0)
        self.assertIn("ghost  crashed lost", out)

    def test_status_reaps_a_killed_run_nobody_waited_on(self):
        """Status is the view an operator opens *because* they are not waiting."""
        with tempfile.TemporaryDirectory() as root:
            from keel import delegaterun

            with patch("keel.delegaterun.subprocess.Popen") as popen:
                popen.return_value.pid = 424243
                run(
                    [
                        "delegate",
                        "run",
                        "--provider",
                        "claude",
                        "--role",
                        "review",
                        "--prompt-file",
                        self._prompt(),
                        "--root",
                        root,
                        "--run-id",
                        "killed",
                        "--detach",
                    ]
                )
            self.assertEqual(delegaterun.load_state(root, "killed")["status"], "running")
            with patch("keel.delegaterun.process_is_alive", return_value=False):
                rc, out, _err = run(["delegate", "status", "--root", root])
        self.assertEqual(rc, 0)
        self.assertIn("killed  crashed lost", out)
        self.assertNotIn("running", out)

    def test_status_on_a_root_with_no_runs_says_so(self):
        with tempfile.TemporaryDirectory() as root:
            rc, out, _err = run(["delegate", "status", "--root", root])
        self.assertEqual(rc, 0)
        self.assertIn("no delegate runs", out)

    def test_delegate_without_a_subcommand_prints_help(self):
        rc, _out, _err = run(["delegate"])
        self.assertEqual(rc, 2)


class TestTddOrderGateOnTheCli(unittest.TestCase):
    """`implement_mode: tdd` end to end: git through the seam, the verdict from core.

    These build a real two-commit branch rather than stubbing `git.commit_log`, because
    the property under test is that the argv keel constructs against a repository yields
    the commit order `keel.tdd` is asked about — a stub would assert keel agrees with
    itself.
    """

    def _repo(self, root: Path, *, tests_first: bool) -> None:
        _run_git(root, "init", "-b", "main")
        _run_git(root, "config", "user.email", "test@example.com")
        _run_git(root, "config", "user.name", "Test User")
        (root / "README.md").write_text("base\n", encoding="utf-8")
        _run_git(root, "add", "README.md")
        _run_git(root, "commit", "-m", "base")
        _run_git(root, "checkout", "-b", "feature")
        tests_dir = root / "tests"
        tests_dir.mkdir()
        src_dir = root / "src"
        src_dir.mkdir()
        first, second = ("tests/test_x.py", "src/x.py")
        if not tests_first:
            first, second = second, first
        (root / first).write_text("first\n", encoding="utf-8")
        _run_git(root, "add", first)
        _run_git(root, "commit", "-m", f"first: {first}")
        (root / second).write_text("second\n", encoding="utf-8")
        _run_git(root, "add", second)
        _run_git(root, "commit", "-m", f"second: {second}")

    def _commit_at(self, root: Path, message: str, *, date: str | None = None) -> None:
        """Commit staged changes, optionally pinning both dates (the ordering test)."""
        env = None
        if date is not None:
            env = dict(os.environ, GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
        subprocess.run(
            ["git", "commit", "-m", message],
            cwd=root,
            check=True,
            capture_output=True,
            text=True,
            env=env,
        )

    def _config(self, build_cmd="'true'", *, mode_line="", test_paths="['tests/**']"):
        return _write_raw(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\nrepo: tmp\n"
            f"gates: [build]\nknobs:\n  build_gate_cmd: {build_cmd}\n{mode_line}"
            "policy_pack:\n  name: tmp\n  test_groups:\n    unit:\n"
            "      command: 'true'\n      paths: ['src/**', 'tests/**']\n"
            f"      test_paths: {test_paths}\n"
        )

    def test_a_test_first_branch_passes_the_gate(self):
        with tempfile.TemporaryDirectory() as d:
            self._repo(Path(d), tests_first=True)
            rc, out, _ = run(["run-gates", self._config(), "--root", d, "--tdd"])
        self.assertEqual(rc, 0)
        self.assertIn("tdd-order", out)
        self.assertNotIn("FAIL", out)

    def test_an_implementation_first_branch_blocks_and_names_the_paths(self):
        with tempfile.TemporaryDirectory() as d:
            self._repo(Path(d), tests_first=False)
            rc, out, _ = run(["run-gates", self._config(), "--root", d, "--tdd"])
        self.assertEqual(rc, 1)
        self.assertIn("FAIL", out)
        self.assertIn("src/x.py", out)
        self.assertIn("BLOCKED", out)

    def test_red_gates_block_the_tdd_gate_even_on_a_test_first_branch(self):
        # The "last gate run is green" half of the contract: the tdd-order gate is
        # evaluated after the others precisely so it can see their verdict.
        with tempfile.TemporaryDirectory() as d:
            self._repo(Path(d), tests_first=True)
            rc, out, _ = run(["run-gates", self._config("'false'"), "--root", d, "--tdd"])
        self.assertEqual(rc, 1)
        self.assertIn("the gates are red", out)

    def test_the_project_knob_needs_no_flag(self):
        with tempfile.TemporaryDirectory() as d:
            self._repo(Path(d), tests_first=False)
            config = self._config(mode_line="  implement_mode: tdd\n")
            rc, out, _ = run(["run-gates", config, "--root", d])
        self.assertEqual(rc, 1)
        self.assertIn("not written test-first", out)

    def test_default_mode_never_runs_the_gate(self):
        with tempfile.TemporaryDirectory() as d:
            self._repo(Path(d), tests_first=False)
            rc, out, _ = run(["run-gates", self._config(), "--root", d])
        self.assertEqual(rc, 0)
        self.assertNotIn("tdd-order", out)

    def test_a_project_declaring_no_test_paths_fails_closed(self):
        with tempfile.TemporaryDirectory() as d:
            self._repo(Path(d), tests_first=True)
            config = _write_raw(
                "extends: keel\ncore_version: '^0.1'\nbase_branch: main\nrepo: tmp\n"
                "gates: [build]\nknobs:\n  build_gate_cmd: 'true'\n"
                "  implement_mode: tdd\n"
            )
            rc, out, _ = run(["run-gates", config, "--root", d])
        self.assertEqual(rc, 1)
        self.assertIn("policy_pack.test_groups", out)

    def test_a_stale_local_base_does_not_put_someone_elses_commit_first(self):
        """keel cuts worktrees from `origin/<base>` while the local branch lags (#1227).

        `main..HEAD` then starts below the branch point, so the base commit the branch was
        cut on top of was judged as this implementer's first commit — and a test-first
        branch was blocked for touching `src/` first. `--first-parent` cannot drop it: it
        is on the branch's own line. The gate reads the range every other gate diffs
        against, which is `refs/remotes/origin/main` here.
        """
        with _git_tmpdir() as d:
            origin, seed, work = Path(d) / "origin.git", Path(d) / "seed", Path(d) / "work"
            subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
            _quiet_background(origin)
            subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
            _quiet_background(seed / ".git")
            for repo in (seed,):
                _run_git(repo, "config", "user.email", "test@example.com")
                _run_git(repo, "config", "user.name", "Test User")
            (seed / "README.md").write_text("base\n", encoding="utf-8")
            _run_git(seed, "add", "-A")
            _run_git(seed, "commit", "-qm", "base")
            _run_git(seed, "remote", "add", "origin", str(origin))
            _run_git(seed, "push", "-q", "origin", "main")
            subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
            _quiet_background(work / ".git")
            _run_git(work, "config", "user.email", "test@example.com")
            _run_git(work, "config", "user.name", "Test User")
            # Someone else lands an implementation change on the base; this clone fetches
            # it but never moves its local `main`.
            (seed / "src").mkdir()
            (seed / "src" / "base.py").write_text("theirs\n", encoding="utf-8")
            _run_git(seed, "add", "-A")
            _run_git(seed, "commit", "-qm", "base: someone else's change")
            _run_git(seed, "push", "-q", "origin", "main")
            _run_git(work, "fetch", "-q", "origin")
            _run_git(work, "checkout", "-q", "-b", "feature", "origin/main")
            (work / "tests").mkdir()
            (work / "tests" / "test_y.py").write_text("first\n", encoding="utf-8")
            _run_git(work, "add", "-A")
            _run_git(work, "commit", "-qm", "tests first")
            (work / "src" / "y.py").write_text("second\n", encoding="utf-8")
            _run_git(work, "add", "-A")
            _run_git(work, "commit", "-qm", "implementation second")
            rc, out, _ = run(["run-gates", self._config(), "--root", str(work), "--tdd"])
        self.assertEqual(rc, 0, out)
        self.assertIn("tdd-order", out)
        self.assertNotIn("src/base.py", out)

    def test_a_tag_named_like_the_base_branch_does_not_move_the_range(self):
        """`main` is a short name, and git resolves `refs/tags/main` before the branch.

        With the tag on the branch's first, implementation-first commit, `main..HEAD` hid
        that commit: what was left began with the tests, and the gate passed a branch that
        was not written test-first. The range now starts at `refs/heads/main` by name.
        """
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self._repo(root, tests_first=False)
            (root / "src" / "z.py").write_text("third\n", encoding="utf-8")
            _run_git(root, "add", "-A")
            _run_git(root, "commit", "-m", "third: src/z.py")
            _run_git(root, "tag", "main", "HEAD~2")
            rc, out, _ = run(["run-gates", self._config(), "--root", d, "--tdd"])
        self.assertEqual(rc, 1, out)
        self.assertIn("not written test-first", out)
        self.assertIn("src/x.py", out)

    def test_a_base_commit_merged_in_later_is_never_the_first_commit(self):
        """The ordering bug: `git log` defaults to commit-*date* order (#1020 review).

        Once the branch integrates its base — ship s10, and any long-lived branch — a
        base commit dated *before* the tests commit sorted ahead of it and was judged as
        this implementer's first commit. A tests-only branch with no implementation of
        its own then passed the blocking gate, and the identical topology with different
        timestamps blocked it.

        The fixture is that exact shape: the base moves with an old date, the branch
        merges it in, and the local `main` ref stays where it was (a stale base ref is
        the normal state in a worktree or a CI clone), so the base commit really is
        inside `main..HEAD`.
        """
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _run_git(root, "init", "-b", "main")
            _run_git(root, "config", "user.email", "test@example.com")
            _run_git(root, "config", "user.name", "Test User")
            (root / "README.md").write_text("base\n", encoding="utf-8")
            _run_git(root, "add", "README.md")
            self._commit_at(root, "base", date="2026-01-01T00:00:00+00:00")
            _run_git(root, "branch", "upstream")
            _run_git(root, "checkout", "-b", "feature")
            (root / "tests").mkdir()
            (root / "tests/test_x.py").write_text("first\n", encoding="utf-8")
            _run_git(root, "add", "tests/test_x.py")
            self._commit_at(root, "tests first", date="2026-01-03T00:00:00+00:00")

            _run_git(root, "checkout", "upstream")
            (root / "src").mkdir()
            (root / "src/base_side.py").write_text("someone else\n", encoding="utf-8")
            _run_git(root, "add", "src/base_side.py")
            # Older than the tests commit: this is what date order puts first.
            self._commit_at(root, "unrelated base work", date="2026-01-02T00:00:00+00:00")
            _run_git(root, "checkout", "feature")
            _run_git(root, "merge", "--no-ff", "-m", "Merge upstream into feature", "upstream")

            rc, out, _ = run(["run-gates", self._config(), "--root", d, "--tdd"])

        # The branch has no implementation commit of its own; the only non-test path in
        # the range came from the base. That must read as "phase B never ran", not as a
        # pass, and not as "the base commit was the first one".
        self.assertEqual(rc, 1)
        self.assertIn("no later commit touches an implementation path", out)
        self.assertNotIn("src/base_side.py", out)

    def test_a_first_commit_that_only_deletes_tests_blocks(self):
        """The name-only bug: `git rm` over the suite looked exactly like writing it."""
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _run_git(root, "init", "-b", "main")
            _run_git(root, "config", "user.email", "test@example.com")
            _run_git(root, "config", "user.name", "Test User")
            (root / "tests").mkdir()
            (root / "src").mkdir()
            (root / "tests/test_a.py").write_text("assert True\n", encoding="utf-8")
            (root / "src/x.py").write_text("x = 1\n", encoding="utf-8")
            _run_git(root, "add", ".")
            _run_git(root, "commit", "-m", "base")
            _run_git(root, "checkout", "-b", "feature")
            _run_git(root, "rm", "-q", "tests/test_a.py")
            _run_git(root, "commit", "-m", "chore: drop the test")
            (root / "src/x.py").write_text("x = 2\n", encoding="utf-8")
            _run_git(root, "add", "src/x.py")
            _run_git(root, "commit", "-m", "feat: change x")

            rc, out, _ = run(["run-gates", self._config(), "--root", d, "--tdd"])

        self.assertEqual(rc, 1)
        self.assertIn("only deletes tests", out)
        self.assertIn("tests/test_a.py", out)

    def test_deleting_the_tests_after_committing_them_blocks(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _run_git(root, "init", "-b", "main")
            _run_git(root, "config", "user.email", "test@example.com")
            _run_git(root, "config", "user.name", "Test User")
            (root / "README.md").write_text("base\n", encoding="utf-8")
            _run_git(root, "add", "README.md")
            _run_git(root, "commit", "-m", "base")
            _run_git(root, "checkout", "-b", "feature")
            (root / "tests").mkdir()
            (root / "src").mkdir()
            (root / "tests/test_a.py").write_text("assert False\n", encoding="utf-8")
            _run_git(root, "add", "tests/test_a.py")
            _run_git(root, "commit", "-m", "test: failing test")
            (root / "src/x.py").write_text("x = 1\n", encoding="utf-8")
            _run_git(root, "add", "src/x.py")
            _run_git(root, "rm", "-q", "tests/test_a.py")
            _run_git(root, "commit", "-m", "feat: x (and the test is gone)")

            rc, out, _ = run(["run-gates", self._config(), "--root", d, "--tdd"])

        self.assertEqual(rc, 1)
        self.assertIn("removes tests", out)
        self.assertIn("tests/test_a.py", out)

    def test_moving_a_test_out_of_the_test_tree_blocks_like_deleting_it(self):
        """`git mv tests/… src/…` is `git rm` wearing a rename (#1020 review, round 3).

        The byte-identical branch with `git rm` already blocked; this one passed, because
        a rename is recorded at its destination and the destination is not a test path.
        Driven through the real CLI so the rename detection git actually emits (`R100`,
        which needs the similarity index to fire) is what is under test.
        """
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _run_git(root, "init", "-b", "main")
            _run_git(root, "config", "user.email", "test@example.com")
            _run_git(root, "config", "user.name", "Test User")
            (root / "README.md").write_text("base\n", encoding="utf-8")
            _run_git(root, "add", "README.md")
            _run_git(root, "commit", "-m", "base")
            _run_git(root, "checkout", "-b", "feature")
            (root / "tests").mkdir()
            (root / "src").mkdir()
            (root / "tests/test_a.py").write_text("assert False\n" * 20, encoding="utf-8")
            _run_git(root, "add", "tests/test_a.py")
            _run_git(root, "commit", "-m", "test: failing test")
            _run_git(root, "mv", "tests/test_a.py", "src/legacy_test_a.py")
            (root / "src/a.py").write_text("a = 1\n", encoding="utf-8")
            _run_git(root, "add", "src/a.py")
            _run_git(root, "commit", "-m", "feat: a (and the test is not a test any more)")

            rc, out, _ = run(["run-gates", self._config(), "--root", d, "--tdd"])

        self.assertEqual(rc, 1)
        self.assertIn("renamed out of the test paths", out)
        self.assertIn("tests/test_a.py", out)

    def test_moving_a_test_within_the_test_tree_stays_fine(self):
        """The control case the fix must not break: an ordinary reorganisation."""
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _run_git(root, "init", "-b", "main")
            _run_git(root, "config", "user.email", "test@example.com")
            _run_git(root, "config", "user.name", "Test User")
            (root / "README.md").write_text("base\n", encoding="utf-8")
            _run_git(root, "add", "README.md")
            _run_git(root, "commit", "-m", "base")
            _run_git(root, "checkout", "-b", "feature")
            (root / "tests").mkdir()
            (root / "src").mkdir()
            (root / "tests/test_a.py").write_text("assert False\n" * 20, encoding="utf-8")
            _run_git(root, "add", "tests/test_a.py")
            _run_git(root, "commit", "-m", "test: failing test")
            (root / "tests/unit").mkdir()
            _run_git(root, "mv", "tests/test_a.py", "tests/unit/test_a.py")
            (root / "src/a.py").write_text("a = 1\n", encoding="utf-8")
            _run_git(root, "add", "src/a.py")
            _run_git(root, "commit", "-m", "feat: a, tests reorganised")

            rc, out, _ = run(["run-gates", self._config(), "--root", d, "--tdd"])

        self.assertEqual(rc, 0)
        self.assertNotIn("FAIL", out)

    def test_ship_records_the_implementer_of_each_phase(self):
        with tempfile.TemporaryDirectory() as d:
            self._repo(Path(d), tests_first=True)
            rc, out, _ = run(
                [
                    "ship",
                    self._config(),
                    "--root",
                    d,
                    "--tdd",
                    "--implementer",
                    "codex:gpt-5",
                    "--phase-implementer",
                    "implementation=claude:opus",
                    "--dry-run",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        phases = data["result"]["run_ledger"]["record"]["run_context"]["implement_phases"]
        self.assertEqual(
            [(p["phase"], p["implementer"]) for p in phases],
            [("tests", "codex:gpt-5"), ("implementation", "claude:opus")],
        )
        self.assertIn("by codex:gpt-5 → implementation", data["result"]["closure_comment"])

    def _refuses(self, value):
        """`ship --phase-implementer <value>` must fail at parse time (argparse exits 2)."""
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
            cli.main(["ship", self._config(), "--phase-implementer", value, "--dry-run"])
        self.assertEqual(ctx.exception.code, 2)
        return err.getvalue()

    def test_phase_implementer_rejects_a_phase_that_is_not_one(self):
        # `review` is a keel role but not an s4 phase; a typo must not silently record a
        # phase nobody will ever read.
        self.assertIn("phase must be one of", self._refuses("review=claude"))

    def test_phase_implementer_rejects_a_malformed_pair(self):
        self.assertIn("must use PHASE=LABEL", self._refuses("claude"))
        self.assertIn("requires an implementer label", self._refuses("tests="))

    def test_ship_publishes_the_mode_and_records_both_phases(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self._repo(root, tests_first=True)
            rc, out, _ = run(["ship", self._config(), "--root", d, "--tdd", "--dry-run", "--json"])
            self.assertEqual(rc, 0)
            data = json.loads(out)
            mode = data["contract"]["implement_mode"]
            self.assertEqual(mode["mode"], "tdd")
            self.assertEqual(mode["source"], "flag:--tdd")
            self.assertEqual(mode["phases"], ["tests", "implementation"])
            self.assertIn("tdd-order", [gate["id"] for gate in data["contract"]["gates"]])
            self.assertIn(
                "tdd-order",
                [outcome["gate"] for outcome in data["result"]["gate_outcomes"]],
            )
            record = data["result"]["run_ledger"]["record"]
            phases = record["run_context"]["implement_phases"]
            self.assertEqual([p["phase"] for p in phases], ["tests", "implementation"])
            self.assertTrue(all(p["commit"] for p in phases))
            self.assertEqual(record["run_context"]["implement_mode"], "tdd")
            self.assertIn("- **Implement:** TDD (tests ", data["result"]["closure_comment"])

    def test_ship_without_the_flag_records_no_implement_mode(self):
        with tempfile.TemporaryDirectory() as d:
            self._repo(Path(d), tests_first=True)
            rc, out, _ = run(["ship", self._config(), "--root", d, "--dry-run", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["contract"]["implement_mode"]["mode"], "default")
        run_context = data["result"]["run_ledger"]["record"]["run_context"]
        self.assertIsNone(run_context["implement_mode"])
        self.assertEqual(run_context["implement_phases"], [])


class TestLoopCommand(unittest.TestCase):
    """``--loop``, ``--loop-iteration`` and ``keel loop brief`` (#1165)."""

    def setUp(self):
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.scratch / "brief.md").write_text("# Brief\n\nDo it.\n", encoding="utf-8")
        self.red = self.scratch / "red.json"
        self.red.write_text(
            json.dumps(
                {
                    "result": {
                        "gate_outcomes": [
                            {
                                "gate": "build",
                                "ok": False,
                                "findings": [{"message": "FAIL test_a"}],
                            },
                            {"gate": "lint", "ok": True, "findings": []},
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
        self.green = self.scratch / "green.json"
        self.green.write_text(json.dumps([{"gate": "build", "ok": True}]), encoding="utf-8")

    def _config(self, loop_lines=""):
        root = self.scratch / "proj"
        (root / ".keel").mkdir(parents=True, exist_ok=True)
        path = root / ".keel" / "project.yaml"
        path.write_text(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
            "repo: tmp\ngates: [build]\nknobs:\n  build_gate_cmd: 'true'\n" + loop_lines,
            encoding="utf-8",
        )
        return str(root), str(path)

    def brief(self, *extra):
        return run(
            [
                "loop",
                "brief",
                "--iteration",
                "1",
                "--brief",
                str(self.scratch / "brief.md"),
                "--gates",
                str(self.red),
                *extra,
            ]
        )

    def test_plan_and_ship_publish_the_loop_policy(self):
        root, config = self._config()
        rc, out, _ = run(["plan", config, "--root", root, "--command", "ship", "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["contract"]["implement_mode"]["loop"]["enabled"], False)
        rc, out, _ = run(["plan", config, "--root", root, "--command", "ship", "--json", "--loop"])
        self.assertEqual(rc, 0)
        loop_block = json.loads(out)["contract"]["implement_mode"]["loop"]
        self.assertEqual((loop_block["enabled"], loop_block["source"]), (True, "flag:--loop"))
        rc, out, _ = run(["ship", config, "--root", root, "--loop", "--dry-run", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["contract"]["implement_mode"]["loop"]["wraps"], "implement")
        block = data["result"]["run_ledger"]["record"]["run_context"]["implement_loop"]
        self.assertEqual((block["enabled"], block["iterations"]), (True, []))
        self.assertIn(
            "- **Implement:** loop (0/3 iterations recorded)", data["result"]["closure_comment"]
        )

    def test_the_knob_selects_the_loop_and_tdd_wraps_phase_b(self):
        root, config = self._config("  implement_mode: tdd\n  loop:\n    max_iterations: 2\n")
        rc, out, _ = run(["plan", config, "--root", root, "--command", "ship", "--json"])
        self.assertEqual(rc, 0)
        loop_block = json.loads(out)["contract"]["implement_mode"]["loop"]
        self.assertEqual(loop_block["source"], "knobs.loop")
        self.assertEqual(loop_block["max_iterations"], 2)
        self.assertEqual(loop_block["wraps"], "implementation")

    def test_ship_without_the_loop_records_none(self):
        root, config = self._config()
        rc, out, _ = run(["ship", config, "--root", root, "--dry-run", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertIsNone(data["result"]["run_ledger"]["record"]["run_context"]["implement_loop"])
        self.assertNotIn("- **Implement:**", data["result"]["closure_comment"])

    def test_ship_records_each_iteration(self):
        root, config = self._config()
        rc, out, _ = run(
            [
                "ship",
                config,
                "--root",
                root,
                "--loop",
                "--implementer",
                "claude:opus",
                "--loop-iteration",
                "2=" + "b" * 40 + ":pass",
                "--loop-iteration",
                "1=" + "a" * 40 + ":FAIL",
                "--dry-run",
                "--json",
            ]
        )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        block = data["result"]["run_ledger"]["record"]["run_context"]["implement_loop"]
        self.assertEqual(
            [(i["iteration"], i["gates_ok"], i["implementer"]) for i in block["iterations"]],
            [(1, False, "claude:opus"), (2, True, "claude:opus")],
        )
        self.assertIn(
            "- **Implement:** loop (2/3 iterations: aaaaaaa red → bbbbbbb green)",
            data["result"]["closure_comment"],
        )

    def test_ship_records_an_explicit_budget_and_judges_against_it(self):
        """`--max-iterations` on ship, so a run records the budget it actually used (#1173).

        `keel loop brief` always took an explicit budget; ship did not, so a run that
        looped four times under `--max-iterations 4` reached s11 and was refused —
        "iteration 4 exceeds the budget of 3" — against a policy it had never run under,
        after the work was done.
        """
        root, config = self._config()
        rc, out, _ = run(
            [
                "ship",
                config,
                "--root",
                root,
                "--loop",
                "--max-iterations",
                "4",
                "--loop-iteration",
                "4=" + "d" * 40 + ":pass",
                "--dry-run",
                "--json",
            ]
        )
        self.assertEqual(rc, 0)
        block = json.loads(out)["result"]["run_ledger"]["record"]["run_context"]["implement_loop"]
        self.assertTrue(block["enabled"])
        self.assertEqual(block["max_iterations"], 4)
        self.assertEqual(block["source"], loop.SOURCE_BUDGET_FLAG)
        self.assertEqual([i["iteration"] for i in block["iterations"]], [4])

    def test_without_the_flag_the_over_budget_refusal_is_unchanged(self):
        root, config = self._config()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc, _, _ = run(
                [
                    "ship",
                    config,
                    "--root",
                    root,
                    "--loop",
                    "--loop-iteration",
                    "4=" + "d" * 40 + ":pass",
                    "--dry-run",
                    "--json",
                ]
            )
        self.assertNotEqual(rc, 0)

    def test_a_run_with_the_loop_off_publishes_no_budget(self):
        # `enabled: false` used to sit beside the resolved default while `iteration_problem`
        # enforced nothing, so the field read as a bound nobody set (#1173).
        root, config = self._config()
        rc, out, _ = run(
            [
                "ship",
                config,
                "--root",
                root,
                "--loop-iteration",
                "1=" + "a" * 40 + ":pass",
                "--dry-run",
                "--json",
            ]
        )
        self.assertEqual(rc, 0)
        block = json.loads(out)["result"]["run_ledger"]["record"]["run_context"]["implement_loop"]
        self.assertFalse(block["enabled"])
        self.assertIsNone(block["max_iterations"])

    def _refuses(self, value):
        root, config = self._config()
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
            cli.main(["ship", config, "--root", root, "--loop-iteration", value, "--dry-run"])
        self.assertEqual(ctx.exception.code, 2)
        return err.getvalue()

    def test_loop_iteration_rejects_malformed_values(self):
        self.assertIn("must use K=SHA:pass|fail", self._refuses("abc"))
        self.assertIn("must be an integer", self._refuses("x=abc:pass"))
        self.assertIn("is 1-based", self._refuses("0=abc:pass"))
        self.assertIn("requires the iteration's commit SHA", self._refuses("1=:pass"))
        # A SHA is hex, 7-40 characters: a shell-shaped string or one with a space is not
        # recorded verbatim into the closure comment.
        self.assertIn("7-40 hex characters", self._refuses("1=abc:pass"))
        self.assertIn("7-40 hex characters", self._refuses("1=$(id) abc:pass"))
        self.assertIn("must be pass or fail", self._refuses("1=abcdef1:maybe"))

    def test_brief_continue_renders_and_writes_the_next_brief(self):
        root, config = self._config("  loop:\n    max_iterations: 3\n")
        out_file = self.scratch / "next.md"
        rc, out, _ = self.brief(
            "--project", config, "--root", root, "--title", "x: y", "--out", str(out_file), "--json"
        )
        self.assertEqual(rc, 0)
        document = json.loads(out)
        self.assertEqual(document["decision"]["status"], "continue")
        self.assertEqual(document["prompt_file"], str(out_file))
        text = out_file.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# Brief\n\nDo it.\n"))
        self.assertIn("     > FAIL test_a", text)
        self.assertIn("subject `loop(2/3): x: y`", text)
        rc, out, _ = self.brief("--project", config, "--root", root)
        self.assertEqual(rc, 0)
        self.assertIn("## Gate output from iteration 1", out)

    def test_brief_done_and_exhausted(self):
        root, config = self._config("  loop:\n    max_iterations: 2\n")
        rc, out, _ = run(
            [
                "loop",
                "brief",
                "--iteration",
                "1",
                "--brief",
                str(self.scratch / "brief.md"),
                "--gates",
                str(self.green),
                "--project",
                config,
                "--json",
            ]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["decision"]["status"], "done")
        rc, out, _ = run(
            [
                "loop",
                "brief",
                "--iteration",
                "1",
                "--brief",
                str(self.scratch / "brief.md"),
                "--gates",
                str(self.green),
                "--project",
                config,
            ]
        )
        self.assertEqual(rc, 0)
        self.assertIn("the loop is done", out)
        rc, out, err = run(
            [
                "loop",
                "brief",
                "--iteration",
                "2",
                "--brief",
                str(self.scratch / "brief.md"),
                "--gates",
                str(self.red),
                "--project",
                config,
                "--json",
            ]
        )
        self.assertEqual(rc, 1)
        self.assertTrue(json.loads(out)["decision"]["blocked"])
        rc, out, _ = run(
            [
                "loop",
                "brief",
                "--iteration",
                "2",
                "--brief",
                str(self.scratch / "brief.md"),
                "--gates",
                str(self.red),
                "--project",
                config,
            ]
        )
        self.assertEqual(rc, 1)
        self.assertIn("the issue is blocked", out)

    def test_brief_without_a_readable_config_is_a_refusal(self):
        rc, out, err = self.brief("--root", str(self.scratch / "nowhere"), "--json")
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(out)["status"], "no-config")
        self.assertIn("knobs.loop is the budget", err)
        rc, _, err = self.brief("--root", str(self.scratch / "nowhere"))
        self.assertEqual(rc, 1)
        self.assertIn("no such file", err)
        root, config = self._config("  loop: {max_iterations: 0}\n")
        rc, _, err = self.brief("--project", config, "--root", root)
        self.assertEqual(rc, 1)
        self.assertIn("refusal", err)

    def test_brief_with_an_explicit_budget_needs_no_config(self):
        rc, out, _ = self.brief(
            "--max-iterations", "5", "--gate-output-max-bytes", "300", "--tdd", "--json"
        )
        self.assertEqual(rc, 0)
        document = json.loads(out)
        self.assertEqual(document["policy"]["source"], "flag:--max-iterations")
        self.assertEqual(document["policy"]["gate_output_max_bytes"], 300)
        self.assertEqual(document["policy"]["wraps"], "implementation")
        self.assertEqual(document["decision"]["budget"], 5)

    def test_brief_gate_output_cap_can_be_overridden_against_a_config(self):
        root, config = self._config("  loop:\n    max_iterations: 3\n")
        rc, out, _ = self.brief(
            "--project", config, "--root", root, "--gate-output-max-bytes", "300", "--tdd", "--json"
        )
        self.assertEqual(rc, 0)
        document = json.loads(out)
        self.assertEqual(document["policy"]["gate_output_max_bytes"], 300)
        self.assertEqual(document["policy"]["wraps"], "implementation")

    def test_a_ship_report_carries_the_severity_the_loop_reads(self):
        """The documented input path: `keel ship --json` -> `keel loop brief --gates`.

        Without `on_fail` and `not_run` on each outcome a failing *soft* gate would hold
        the loop open and an unrun blocking gate would read as a pass, so the report
        has to carry them for the loop's decision to be the one the docs describe.
        """
        root, config = self._config("  loop:\n    max_iterations: 3\n")
        Path(config).write_text(
            Path(config)
            .read_text(encoding="utf-8")
            .replace("build_gate_cmd: 'true'", "build_gate_cmd: 'false'"),
            encoding="utf-8",
        )
        rc, out, _ = run(["ship", config, "--root", root, "--dry-run", "--json"])
        # A red build blocks the assessment — exit 1 — which is exactly the report the
        # loop is handed: the run is not done, and the document says why.
        self.assertEqual(rc, 1)
        outcome = json.loads(out)["result"]["gate_outcomes"][0]
        self.assertEqual((outcome["gate"], outcome["ok"]), ("build", False))
        self.assertEqual((outcome["on_fail"], outcome["not_run"]), ("block", False))
        report = self.scratch / "ship.json"
        report.write_text(out, encoding="utf-8")
        rc, out, _ = run(
            [
                "loop",
                "brief",
                "--iteration",
                "1",
                "--brief",
                str(self.scratch / "brief.md"),
                "--gates",
                str(report),
                "--project",
                config,
                "--root",
                root,
                "--json",
            ]
        )
        self.assertEqual(rc, 0)
        document = json.loads(out)
        self.assertEqual(document["decision"]["status"], "continue")
        self.assertEqual(document["decision"]["blocking"], ["build"])
        soft = self.scratch / "soft.json"
        soft.write_text(
            json.dumps([{"gate": "bandit", "ok": False, "on_fail": "suggest"}]), encoding="utf-8"
        )
        rc, out, _ = run(
            [
                "loop",
                "brief",
                "--iteration",
                "1",
                "--brief",
                str(self.scratch / "brief.md"),
                "--gates",
                str(soft),
                "--project",
                config,
                "--root",
                root,
                "--json",
            ]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["decision"]["status"], "done")

    def test_brief_resolves_the_policy_as_ship_did(self):
        """`loop brief` publishes the source the contract published — no `flag:--loop`
        for a knob-derived budget, and a project whose loop is off is a refusal."""
        root, config = self._config()
        rc, out, err = self.brief("--project", config, "--root", root, "--json")
        self.assertEqual(rc, 1)
        document = json.loads(out)
        self.assertEqual(document["status"], "off")
        self.assertIn("pass --loop", err)
        rc, out, _ = self.brief("--project", config, "--root", root, "--loop", "--json")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["policy"]["source"], "flag:--loop")
        root, config = self._config("  loop:\n    max_iterations: 4\n")
        rc, out, _ = self.brief("--project", config, "--root", root, "--json")
        self.assertEqual(rc, 0)
        policy = json.loads(out)["policy"]
        self.assertEqual((policy["source"], policy["max_iterations"]), ("knobs.loop", 4))
        root, config = self._config("  loop:\n    enabled: false\n    max_iterations: 4\n")
        rc, out, _ = self.brief("--project", config, "--root", root, "--json")
        self.assertEqual((rc, json.loads(out)["status"]), (1, "off"))
        rc, out, _ = self.brief("--project", config, "--root", root, "--loop", "--json")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["policy"]["max_iterations"], 4)

    def test_brief_flags_hold_the_bounds_the_schema_holds_the_knob_to(self):
        for flag, value, bounds in (
            ("--max-iterations", "50", "1..10"),
            ("--max-iterations", "0", "1..10"),
            ("--gate-output-max-bytes", "1", "at least 256"),
        ):
            with self.subTest(flag=flag, value=value):
                err = io.StringIO()
                with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
                    cli.main(
                        [
                            "loop",
                            "brief",
                            "--iteration",
                            "1",
                            "--brief",
                            str(self.scratch / "brief.md"),
                            "--gates",
                            str(self.red),
                            flag,
                            value,
                        ]
                    )
                self.assertEqual(ctx.exception.code, 2)
                self.assertIn(f"must be an integer in {bounds}", err.getvalue())

    def test_brief_refuses_an_empty_report_and_a_rendered_base(self):
        empty = self.scratch / "empty.json"
        empty.write_text("[]", encoding="utf-8")
        rc, _, err = self.brief("--gates", str(empty), "--max-iterations", "3")
        self.assertEqual(rc, 1)
        self.assertIn("names no gate", err)
        rc, out, _ = self.brief("--max-iterations", "3")
        self.assertEqual(rc, 0)
        rendered = self.scratch / "rendered.md"
        rendered.write_text(out, encoding="utf-8")
        rc, _, err = self.brief("--brief", str(rendered), "--max-iterations", "3")
        self.assertEqual(rc, 1)
        self.assertIn("already carries the loop marker", err)

    def test_the_brief_survives_a_console_that_cannot_encode_it(self):
        """Windows pipes default to a codec without ✓; --out is written, stdout degrades."""
        ticks = self.scratch / "ticks.json"
        ticks.write_text(
            json.dumps([{"gate": "build", "ok": False, "findings": [{"message": "✓ 3 ✗ 1"}]}]),
            encoding="utf-8",
        )

        class Narrow(io.StringIO):
            encoding = "ascii"

            def write(self, text):
                text.encode("ascii")  # raises UnicodeEncodeError as a cp1252 pipe would
                return super().write(text)

        out, err = Narrow(), io.StringIO()
        target = self.scratch / "next.md"
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(
                [
                    "loop",
                    "brief",
                    "--iteration",
                    "1",
                    "--brief",
                    str(self.scratch / "brief.md"),
                    "--gates",
                    str(ticks),
                    "--max-iterations",
                    "3",
                    "--out",
                    str(target),
                ]
            )
        self.assertEqual(rc, 0)
        self.assertIn("\\u2713 3 \\u2717 1", out.getvalue())
        self.assertIn("✓ 3 ✗ 1", target.read_text(encoding="utf-8"))

    def test_ship_refuses_a_contradictory_iteration_record(self):
        root, config = self._config("  loop:\n    max_iterations: 3\n")
        base = ["ship", config, "--root", root, "--dry-run", "--json", "--loop-iteration"]
        rc, _, err = run(
            base + ["1=" + "a" * 40 + ":fail", "--loop-iteration", "1=" + "b" * 40 + ":pass"]
        )
        self.assertEqual(rc, 2)
        self.assertIn("iteration 1 is recorded twice", err)
        rc, _, err = run(base + ["9=" + "c" * 40 + ":pass"])
        self.assertEqual(rc, 2)
        self.assertIn("iteration 9 exceeds the budget of 3", err)
        # A SHA is recorded as git spells it, and a policy that is off bounds nothing.
        root, config = self._config()
        rc, out, _ = run(
            [
                "ship",
                config,
                "--root",
                root,
                "--dry-run",
                "--json",
                "--loop-iteration",
                "4=ABCDEF0:pass",
            ]
        )
        self.assertEqual(rc, 0)
        block = json.loads(out)["result"]["run_ledger"]["record"]["run_context"]["implement_loop"]
        self.assertEqual((block["enabled"], block["iterations"][0]["commit"]), (False, "abcdef0"))

    LEGOS = {
        "soft-scan.md": "---\nid: soft-scan\nslot: tester\nkind: command\non_fail: suggest\n"
        "run: 'false'\n---\n",
        "design-parity.md": "---\nid: design-parity\nslot: tester\nkind: agentic\n"
        "on_fail: block\nagent: inherit\n---\nCompare the screens.\n",
        "release-check.md": "---\nid: release-check\nslot: pre-merge\nkind: command\n"
        "on_fail: block\nrun: 'false'\n---\n",
    }

    def _scoped_project(self, build_cmd):
        root = self.scratch / "scoped"
        ext = root / ".keel" / "extensions"
        ext.mkdir(parents=True, exist_ok=True)
        for name, text in self.LEGOS.items():
            (ext / name).write_text(text, encoding="utf-8")
        config = root / ".keel" / "project.yaml"
        config.write_text(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\nrepo: tmp\n"
            "gates: [build, jury]\nknobs:\n"
            f"  build_gate_cmd: {build_cmd}\n  loop:\n    max_iterations: 2\n"
            "extensions:\n  tester: [soft-scan.md, design-parity.md]\n"
            "  pre-merge: [release-check.md]\n",
            encoding="utf-8",
        )
        return str(root), str(config)

    def test_run_gates_json_scopes_the_loop_to_the_gates_it_can_make_green(self):
        """The packaged recipe, as the adapter writes it, end to end.

        `keel run-gates --phases guard,test --defer-jury --json` -> `keel loop brief`. A
        failing soft gate, an agentic blocking gate nobody ran, a pre-merge gate that needs
        the PR and a jury the loop must not convene are all *listed* — and none of them
        holds the loop open or counts as green. Only the build decides.

        The invocation carries `--phases` and the exit code is asserted to be **0**,
        because without both this test passed identically before #1172 and would pass
        again if the scope were deleted from the runner and the adapter.
        """
        root, config = self._scoped_project("'true'")
        with patch("keel.git.diff", return_value=""):
            rc, out, _ = run(
                [
                    "run-gates",
                    config,
                    "--root",
                    root,
                    "--phase",
                    "s4",
                    "--phases",
                    "guard,test",
                    "--defer-jury",
                    "--json",
                ]
            )
        # The scope means release-check never ran, so the exit reflects only what the loop
        # judged. Before #1172 this was 1, which is why the fence carried `|| true`.
        self.assertEqual(rc, 0)
        report = json.loads(out)
        self.assertEqual(report["schema_version"], "keel.run-gates.v1")
        self.assertFalse(report["jury_run"])
        by_id = {o["gate"]: o for o in report["gate_outcomes"]}
        self.assertEqual((by_id["jury"]["not_run"], by_id["jury"]["ok"]), (True, True))
        self.assertTrue(by_id["design-parity"]["not_run"])
        self.assertEqual(by_id["soft-scan"]["on_fail"], "suggest")
        self.assertEqual(
            {g["id"]: g["phase"] for g in report["gates"]}["release-check"], "pre-merge"
        )
        # Reported, with its severity, and never executed.
        self.assertTrue(by_id["release-check"]["not_run"])
        self.assertEqual(by_id["release-check"]["on_fail"], "block")
        gates_file = self.scratch / "iter-1.json"
        gates_file.write_text(out, encoding="utf-8")
        rc, out, _ = self.brief(
            "--gates", str(gates_file), "--project", config, "--root", root, "--json"
        )
        self.assertEqual(rc, 0)
        document = json.loads(out)
        self.assertEqual(document["decision"]["status"], "done")
        self.assertEqual(document["decision"]["blocking"], [])
        self.assertEqual(
            document["decision"]["deferred"], ["jury", "design-parity", "release-check"]
        )
        # A red build beside them is still the loop's to fix, and only the build.
        root, config = self._scoped_project("'false'")
        with patch("keel.git.diff", return_value=""):
            _, out, _ = run(["run-gates", config, "--root", root, "--defer-jury", "--json"])
        gates_file.write_text(out, encoding="utf-8")
        rc, out, _ = self.brief(
            "--gates",
            str(gates_file),
            "--project",
            config,
            "--root",
            root,
            "--iteration",
            "2",
            "--json",
        )
        self.assertEqual(rc, 1)
        document = json.loads(out)
        self.assertEqual(document["decision"]["status"], "budget-exhausted")
        self.assertEqual(document["decision"]["blocking"], ["build"])

    def test_brief_refuses_unreadable_inputs(self):
        rc, _, err = run(
            [
                "loop",
                "brief",
                "--iteration",
                "1",
                "--brief",
                str(self.scratch / "missing.md"),
                "--gates",
                str(self.red),
                "--max-iterations",
                "3",
            ]
        )
        self.assertEqual(rc, 1)
        self.assertIn("cannot read the loop inputs", err)
        bad = self.scratch / "bad.json"
        bad.write_text("{", encoding="utf-8")
        rc, _, err = run(
            [
                "loop",
                "brief",
                "--iteration",
                "1",
                "--brief",
                str(self.scratch / "brief.md"),
                "--gates",
                str(bad),
                "--max-iterations",
                "3",
            ]
        )
        self.assertEqual(rc, 1)
        self.assertIn("not valid JSON", err)
        shape = self.scratch / "shape.json"
        shape.write_text(json.dumps({"gate_outcomes": "x"}), encoding="utf-8")
        rc, _, err = run(
            [
                "loop",
                "brief",
                "--iteration",
                "1",
                "--brief",
                str(self.scratch / "brief.md"),
                "--gates",
                str(shape),
                "--max-iterations",
                "3",
            ]
        )
        self.assertEqual(rc, 1)
        self.assertIn("gate report must be", err)


_LAND_SINK_LINES = [
    "  capture:",
    "    enabled: true",
    "    mode: extension",
    "    learning:",
    "      enabled: true",
    "      mode: create-learning",
    "      sink: {}",
]


#: Settings written into every repository `_land_repo` builds, to stop git starting work
#: that *outlives the command which triggered it*. Measured on git 2.54, not assumed:
#: a `git commit`, a `git fetch` and the receiving end of a push each spawn
#: `git maintenance run --auto --quiet --detach`, and `maintenance.auto=false` in the
#: repository being written to stops that spawn. A `git clone` spawns no maintenance. `gc.auto=0`
#: is belt-and-braces for older git, where the same hook is `git gc --auto`.
#:
#: What is **not** established is that this detached maintenance is what produced #1283.
#: Its `ENOTEMPTY` is on `origin.git` itself — a new top-level entry — and listing the bare
#: repo right after a push never showed one. So this removes the one mechanism that is known
#: to run unsupervised here; it is not a demonstrated cause, and `_git_tmpdir` is what
#: actually keeps the flake from failing a job.
#:
#: They are written into each repository rather than passed as `-c` on the commands,
#: because the process that would start the background work is not the one being run: a
#: push is served by `git-receive-pack` *inside the bare repo*, and `GIT_TRACE=1` shows the
#: spawn line unsetting `GIT_CONFIG_PARAMETERS`, so the pushing client's `-c` flags never
#: reach it.
_GIT_NO_BACKGROUND = (("gc.auto", "0"), ("maintenance.auto", "false"))


def _quiet_background(git_dir: Path) -> None:
    """Write `_GIT_NO_BACKGROUND` into the repository at `git_dir` (bare or `.git`)."""
    for key, value in _GIT_NO_BACKGROUND:
        subprocess.run(
            ["git", "--git-dir", str(git_dir), "config", key, value],
            check=True,
            capture_output=True,
            text=True,
        )


def _git_tmpdir() -> tempfile.TemporaryDirectory:
    """Scratch space for a fixture that builds real git repositories, whose teardown
    cannot fail a test.

    `TemporaryDirectory` removes the tree by scanning it and then calling `rmdir`. If
    anything writes into `origin.git` between those two steps the `rmdir` raises
    `ENOTEMPTY` — errno 39 on Linux, where #1283 was seen; 66 on macOS, 41 on Windows —
    and because it happens in teardown it surfaces as a test **error**: a job fails for a
    reason unrelated to the change under review (twice in one session, never in an
    assertion). Cleanup is best-effort here — the tree sits under the OS temp root and is
    reclaimed either way, so an unremoved directory is not worth a red build.
    """
    return tempfile.TemporaryDirectory(ignore_cleanup_errors=True)


def _land_repo(tmp: Path, *, seed_learning: str | None = None) -> tuple[Path, Path]:
    """A bare origin plus a clone whose *primary checkout holds `main`*, and a worktree.

    This is keel's own topology, and reproducing it is the point: s2, `overnight` and
    `swarm` all run s0-s12 inside a worktree while the primary checkout sits on the
    base branch, so `git switch main` there exits 128 with *'main' is already used by
    worktree*. A fixture that used a plain checkout would pass against a recipe that
    can never run (#1163).
    """
    origin, seed, work = tmp / "origin.git", tmp / "seed", tmp / "work"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    _quiet_background(origin)
    subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
    _quiet_background(seed / ".git")
    _run_git(seed, "config", "user.email", "t@example.com")
    _run_git(seed, "config", "user.name", "T")
    (seed / "keep.txt").write_text("keep\n", encoding="utf-8")
    if seed_learning is not None:
        (seed / ".keel" / "learning").mkdir(parents=True)
        (seed / ".keel" / "learning" / "old.md").write_text(seed_learning, encoding="utf-8")
    _run_git(seed, "add", "-A")
    _run_git(seed, "commit", "-qm", "init")
    _run_git(seed, "remote", "add", "origin", str(origin))
    _run_git(seed, "push", "-q", "origin", "main")
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
    _quiet_background(work / ".git")
    _run_git(work, "config", "user.email", "t@example.com")
    _run_git(work, "config", "user.name", "T")
    _run_git(work, "worktree", "add", "-q", str(work / "wt"), "-b", "feature", "origin/main")
    return origin, work / "wt"


def _origin_files(origin: Path) -> list[str]:
    out = subprocess.run(
        ["git", "--git-dir", str(origin), "ls-tree", "-r", "main", "--name-only"],
        check=True,
        capture_output=True,
        text=True,
    )
    return sorted(line for line in out.stdout.splitlines() if line.strip())


def _origin_commits(origin: Path) -> int:
    out = subprocess.run(
        ["git", "--git-dir", str(origin), "rev-list", "--count", "main"],
        check=True,
        capture_output=True,
        text=True,
    )
    return int(out.stdout.strip())


class TestLandScratchDirTeardown(unittest.TestCase):
    """`_git_tmpdir` — a teardown that cannot fail a test (#1283).

    The flake is a timing race, so these tests *inject* it rather than wait for it.
    `rmtree` scans a directory, removes what it saw, then calls `rmdir`; the race is a
    new entry appearing in between, which makes that `rmdir` raise `ENOTEMPTY`. Wrapping
    `os.unlink` so it re-creates a sibling reproduces exactly that window, and does so on
    every platform — no permission tricks, which CPython's own cleanup defeats by
    resetting the mode and retrying.
    """

    def _racy_dir(self):
        """A directory whose last unlink puts a file back — the shape of the race, not a
        claim about which process produced it in CI."""
        fired = []
        real_unlink = os.unlink

        def unlink(path, *args, **kwargs):
            real_unlink(path, *args, **kwargs)
            if not fired:
                fired.append(True)
                (self.stuck / "late").write_text("x", encoding="utf-8")

        return unlink

    def _prepare(self, holder):
        self.stuck = Path(holder.name) / "stuck"
        self.stuck.mkdir()
        (self.stuck / "child").write_text("x", encoding="utf-8")
        self.addCleanup(shutil.rmtree, holder.name, ignore_errors=True)

    def test_cleanup_does_not_raise_when_the_tree_refills_mid_removal(self):
        holder = _git_tmpdir()
        self._prepare(holder)
        with patch("os.unlink", new=self._racy_dir()):
            holder.cleanup()  # the assertion is that this returns at all

    def test_a_plain_temporary_directory_does_raise_there(self):
        """Vacuity: without this, the test above would pass on any factory at all.

        Pinned to `ENOTEMPTY` rather than any `OSError`, so a cleanup that started
        failing for an unrelated reason could not keep this test green.
        """
        holder = tempfile.TemporaryDirectory()
        self._prepare(holder)
        with patch("os.unlink", new=self._racy_dir()), self.assertRaises(OSError) as caught:
            holder.cleanup()
        self.assertEqual(errno.ENOTEMPTY, caught.exception.errno)

    def test_the_fixture_repositories_have_background_work_switched_off(self):
        """The other half of #1283: keep the race from happening, not just from failing."""
        with _git_tmpdir() as tmp:
            origin, wt = _land_repo(Path(tmp))
            for git_dir in (origin, Path(tmp) / "work" / ".git", Path(tmp) / "seed" / ".git"):
                for key, value in _GIT_NO_BACKGROUND:
                    got = subprocess.run(
                        ["git", "--git-dir", str(git_dir), "config", "--get", key],
                        capture_output=True,
                        text=True,
                    )
                    with self.subTest(git_dir=git_dir.name, key=key):
                        self.assertEqual(got.stdout.strip(), value)
            self.assertTrue(wt.exists())


class TestCoveredHeadsWalk(unittest.TestCase):
    """`_covered_heads` — which heads the current one answers for (#1203).

    It walks back from the head while the tip is a capture commit on top of its one
    parent, and stops at the first commit that is anything else. Driven here through a
    fake commit reader, because the walk is the I/O and the judgement is
    `capture.capture_only_descent`, tested on its own.
    """

    MARKER = "chore(learning): x\n\nkeel.capture-land.v1: pr=7 issue=- path=.keel/learning/a.md\n"

    def _config(self, *, sink=True):
        lines = (
            [
                "  capture:",
                "    enabled: true",
                "    mode: extension",
                "    learning:",
                "      enabled: true",
                "      mode: create-learning",
                "      sink:",
                "        kind: markdown-dir",
            ]
            if sink
            else []
        )
        return cli.cfg.load_config(
            _write_config_with_ledger("'true'", extra_policy_pack_lines=lines)
        )

    def _walk(self, history, *, head="TIP", sink=True, head_repo="o/r"):
        def facts(owner_repo, sha, *, cwd):
            return history.get(sha)

        with patch.object(cli, "_commit_facts", side_effect=facts):
            return cli._covered_heads(
                self._config(sink=sink), "o/r", 7, head, cwd=".", head_repo=head_repo
            )

    def _capture(self, sha, parent, path=".keel/learning/a.md"):
        return {
            "sha": sha,
            "parents": [parent],
            "message": self.MARKER,
            "files": [path],
            "statuses": ["added"],
        }

    def _code(self, sha, parent):
        return {
            "sha": sha,
            "parents": [parent],
            "message": "fix: x",
            "files": ["src/x.py"],
            "statuses": ["modified"],
        }

    def test_the_commit_reader_takes_the_api_shape_apart(self):
        payload = {
            "sha": "TIP",
            "parents": [{"sha": "REVIEWED"}, "junk"],
            "commit": {"message": self.MARKER},
            "files": [{"filename": ".keel/learning/a.md", "status": "added"}, "junk"],
        }
        with patch.object(cli, "_gh_json", return_value=payload):
            facts = cli._commit_facts("o/r", "TIP", cwd=".")
        self.assertEqual(
            facts,
            {
                "sha": "TIP",
                "parents": ["REVIEWED"],
                "message": self.MARKER,
                "files": [".keel/learning/a.md"],
                "statuses": ["added"],
            },
        )

    def test_a_rename_is_read_as_the_two_paths_it_touches(self):
        # The API's one `renamed` entry names where the file went *and* where it came from.
        payload = {
            "sha": "TIP",
            "parents": [{"sha": "REVIEWED"}],
            "commit": {"message": self.MARKER},
            "files": [
                {
                    "filename": ".keel/learning/a.md",
                    "previous_filename": "src/keel/cli.py",
                    "status": "renamed",
                }
            ],
        }
        with patch.object(cli, "_gh_json", return_value=payload):
            facts = cli._commit_facts("o/r", "TIP", cwd=".")
        self.assertEqual(facts["files"], ["src/keel/cli.py", ".keel/learning/a.md"])
        self.assertEqual(facts["statuses"], ["renamed"])
        # And the walk refuses it, end to end through the reader.
        with patch.object(cli, "_gh_json", return_value=payload):
            self.assertEqual(
                cli._covered_heads(self._config(), "o/r", 7, "TIP", cwd=".", head_repo="o/r"), ()
            )

    def test_an_unreadable_or_malformed_commit_reads_as_nothing_usable(self):
        # Unreadable is `None`, and a shape the API did not document yields `None` fields
        # — which `capture_only_descent` refuses, so the walk stops rather than guessing.
        with patch.object(cli, "_gh_json", side_effect=ValueError("gh api failed")):
            self.assertIsNone(cli._commit_facts("o/r", "TIP", cwd="."))
        with patch.object(cli, "_gh_json", return_value={"sha": "TIP", "commit": "nope"}):
            facts = cli._commit_facts("o/r", "TIP", cwd=".")
        self.assertEqual(
            facts,
            {"sha": "TIP", "parents": None, "message": None, "files": None, "statuses": None},
        )

    def test_the_panel_pin_is_read_from_a_covered_head(self):
        """A pin removes requirements, so it keeps the one-head rule — asked once per head.

        Every source the pin ranks was written before the lesson landed. Asked only about
        the landing's head, all three missed, the pin came back `None`, and the caller
        probed this machine for the panel — re-deriving the review contract from the
        landing host's availability, the rewrite #1066 and #1068 exist to stop.
        """
        seen = []

        def pin(record, *, head_sha, closure_panel_decision, panel_verdict_posted):
            seen.append(head_sha)
            return {"decision": "sat", "head": head_sha} if head_sha == "REVIEWED" else None

        artifacts = {
            "head_sha": "WITH-LESSON",
            "covered_heads": ("REVIEWED",),
            "pr_comments": [],
            "pr_reviews": [],
        }
        with patch.object(cli.juryavail, "pin", side_effect=pin):
            decision = cli._shipped_jury_availability(artifacts, None)
        self.assertEqual(decision, {"decision": "sat", "head": "REVIEWED"})
        # The landing's own head is asked first; the covered one answers.
        self.assertEqual(seen, ["WITH-LESSON", "REVIEWED"])

    def test_with_nothing_covered_the_pin_is_exactly_what_it_was(self):
        artifacts = {"head_sha": "H", "covered_heads": (), "pr_comments": [], "pr_reviews": []}
        with patch.object(cli.juryavail, "pin", return_value=None) as pin:
            self.assertIsNone(cli._shipped_jury_availability(artifacts, None))
        self.assertEqual(pin.call_count, 1)

    def test_one_capture_commit_covers_the_head_it_was_built_on(self):
        history = {"TIP": self._capture("TIP", "REVIEWED"), "REVIEWED": self._code("REVIEWED", "B")}
        self.assertEqual(self._walk(history), ("REVIEWED",))

    def test_two_capture_commits_cover_both_heads_behind_them(self):
        history = {
            "TIP": self._capture("TIP", "MID", ".keel/learning/b.md"),
            "MID": self._capture("MID", "REVIEWED"),
            "REVIEWED": self._code("REVIEWED", "B"),
        }
        self.assertEqual(self._walk(history), ("MID", "REVIEWED"))

    def test_a_code_commit_at_the_tip_covers_nothing(self):
        # The ordinary case, and the one that must be byte-identical to before.
        self.assertEqual(self._walk({"TIP": self._code("TIP", "B")}), ())

    def test_an_unreadable_commit_stops_the_walk(self):
        self.assertEqual(self._walk({}), ())

    def test_a_project_with_no_in_repo_sink_is_never_exempt(self):
        # The exemption exists for the landing; without it, a marker and a path must not
        # become a way past a pin.
        history = {"TIP": self._capture("TIP", "REVIEWED")}
        self.assertEqual(self._walk(history, sink=False), ())

    def test_a_fork_head_is_refused_the_exemption(self):
        # The same capture-commit history that covers a reviewed head in the base repo
        # (test_one_capture_commit_covers_the_head_it_was_built_on) must cover nothing when
        # the head lives in a fork: only keel's own capture-land, pushing to the base repo,
        # is the mechanism this exemption serves, and a fork author owns their head branch,
        # so an unreviewed capture commit there could otherwise ride a pin onto it (#1247).
        history = {"TIP": self._capture("TIP", "REVIEWED"), "REVIEWED": self._code("REVIEWED", "B")}
        self.assertEqual(self._walk(history, head_repo="attacker/r"), ())
        # A deleted-fork PR (no head repo at all) is refused for the same reason.
        self.assertEqual(self._walk(history, head_repo=None), ())
        # And the base repo itself still walks, so the guard did not break the mechanism.
        self.assertEqual(self._walk(history, head_repo="o/r"), ("REVIEWED",))

    def test_no_head_covers_nothing(self):
        self.assertEqual(self._walk({}, head=None), ())

    def test_the_walk_is_bounded(self):
        # A long run of capture commits stops at the limit rather than reading on.
        history = {}
        for i in range(cli._COVERED_HEADS_LIMIT + 5):
            history[f"C{i}"] = self._capture(f"C{i}", f"C{i + 1}", f".keel/learning/{i}.md")
        covered = self._walk(history, head="C0")
        self.assertEqual(len(covered), cli._COVERED_HEADS_LIMIT)


class TestCaptureLand(unittest.TestCase):
    """`keel capture-land` — the mechanism #1163 picked.

    It is **not** a merge path: it pushes one commit carrying one file to the base
    branch. `keel merge` at s10 stays the only way a pull request reaches that branch.
    """

    def _config(self, wt: Path) -> str:
        path = wt / "project.yaml"
        path.write_text(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
            "repo: tmp\ngates: [build]\nknobs:\n  build_gate_cmd: 'true'\n"
            "policy_pack:\n  name: tmp\n  reports:\n"
            "    run_ledger: 'state/runs.jsonl'\n" + "\n".join(_LAND_SINK_LINES) + "\n",
            encoding="utf-8",
        )
        return str(path)

    def _write_lesson(self, wt: Path, name: str, body: str = "# Lesson\n") -> str:
        (wt / ".keel" / "learning").mkdir(parents=True, exist_ok=True)
        (wt / ".keel" / "learning" / name).write_text(body, encoding="utf-8")
        return f".keel/learning/{name}"

    def test_lands_from_a_worktree_without_checking_out_the_base_branch(self):
        with _git_tmpdir() as tmp:
            origin, wt = _land_repo(Path(tmp))
            # The recipe #1163 ruled out, proven unavailable on this very fixture.
            switched = subprocess.run(
                ["git", "switch", "main"], cwd=wt, capture_output=True, text=True
            )
            # The exit code carries the property; git's wording is not keel's to pin.
            self.assertNotEqual(switched.returncode, 0)

            artifact = self._write_lesson(wt, "a.md")
            rc, out, _ = run(
                [
                    "capture-land",
                    self._config(wt),
                    "--root",
                    str(wt),
                    "--pr",
                    "7",
                    "--artifact",
                    artifact,
                    "--json",
                ]
            )
            payload = json.loads(out)
            self.assertEqual(rc, 0)
            self.assertEqual(payload["status"], "landed")
            self.assertEqual(_origin_files(origin), [".keel/learning/a.md", "keep.txt"])

    def test_the_landing_commit_adds_only_the_lesson(self):
        with _git_tmpdir() as tmp:
            origin, wt = _land_repo(Path(tmp), seed_learning="# Older lesson\n")
            artifact = self._write_lesson(wt, "b.md")
            rc, _, _ = run(
                [
                    "capture-land",
                    self._config(wt),
                    "--root",
                    str(wt),
                    "--pr",
                    "8",
                    "--artifact",
                    artifact,
                ]
            )
            # Everything already on the base branch survives, the sibling lesson included.
            self.assertEqual(rc, 0)
            self.assertEqual(
                _origin_files(origin),
                [".keel/learning/b.md", ".keel/learning/old.md", "keep.txt"],
            )
            self.assertEqual(_origin_commits(origin), 2)

    def test_re_running_lands_nothing_a_second_time(self):
        with _git_tmpdir() as tmp:
            origin, wt = _land_repo(Path(tmp))
            config, artifact = self._config(wt), self._write_lesson(wt, "c.md")
            argv = ["capture-land", config, "--root", str(wt), "--pr", "9", "--artifact", artifact]
            run(argv)
            rc, out, _ = run([*argv, "--json"])
            payload = json.loads(out)
            self.assertEqual(rc, 0)
            self.assertEqual(payload["status"], "already-landed")
            # A resumed or retried s11 must not add a commit per attempt.
            self.assertEqual(_origin_commits(origin), 2)

    def test_a_concurrent_ship_is_retried_onto_the_branch_it_pushed(self):
        with _git_tmpdir() as tmp:
            origin, wt = _land_repo(Path(tmp))
            config, artifact = self._config(wt), self._write_lesson(wt, "mine.md")
            real_push = git.push_commit
            state = {"raced": False}

            def _race(remote, commit, ref, *, cwd=None, _run=None):
                # Another ship lands its own lesson between this run's read of the base
                # branch and its push, exactly once - so the first push is rejected.
                if not state["raced"]:
                    state["raced"] = True
                    other = Path(tmp) / "other"
                    subprocess.run(["git", "clone", "-q", str(origin), str(other)], check=True)
                    _run_git(other, "config", "user.email", "o@example.com")
                    _run_git(other, "config", "user.name", "O")
                    (other / ".keel" / "learning").mkdir(parents=True)
                    (other / ".keel" / "learning" / "theirs.md").write_text("t\n", encoding="utf-8")
                    _run_git(other, "add", "-A")
                    _run_git(other, "commit", "-qm", "theirs")
                    _run_git(other, "push", "-q", "origin", "main")
                return real_push(remote, commit, ref, cwd=cwd, _run=_run)

            with patch.object(git, "push_commit", _race):
                rc, out, _ = run(
                    [
                        "capture-land",
                        config,
                        "--root",
                        str(wt),
                        "--pr",
                        "10",
                        "--artifact",
                        artifact,
                        "--json",
                    ]
                )
            payload = json.loads(out)
            self.assertEqual(rc, 0)
            self.assertEqual(payload["status"], "landed")
            self.assertEqual(
                [attempt["status"] for attempt in payload["attempts"]], ["contended", "landed"]
            )
            # Both ships' lessons are on the base branch: the retry rebuilt onto theirs
            # rather than forcing over it.
            self.assertEqual(
                _origin_files(origin),
                [".keel/learning/mine.md", ".keel/learning/theirs.md", "keep.txt"],
            )

    def test_a_branch_that_keeps_moving_exhausts_the_budget_and_fails(self):
        with _git_tmpdir() as tmp:
            _, wt = _land_repo(Path(tmp))
            config, artifact = self._config(wt), self._write_lesson(wt, "d.md")
            rejected = CommandResult(ok=False, code=1, output="! [rejected] (fetch first)")
            with patch.object(git, "push_commit", lambda *a, **k: rejected):
                rc, out, _ = run(
                    [
                        "capture-land",
                        config,
                        "--root",
                        str(wt),
                        "--pr",
                        "11",
                        "--artifact",
                        artifact,
                        "--attempts",
                        "2",
                        "--json",
                    ]
                )
            payload = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertEqual(payload["status"], "failed")
        self.assertEqual(len(payload["attempts"]), 2)
        self.assertIn("moved under every one of", payload["detail"])
        # The last attempt's own words survive the loop. Replacing them with the
        # generic sentence alone is what let a permanent refusal be reported as a
        # branch that moved, with the server's reason nowhere in the output.
        self.assertIn("fetch first", payload["detail"])

    def test_a_remote_that_refuses_is_not_retried(self):
        """A protected base branch is a refusal, not contention — against a real hook.

        `pre-receive` declining is what a protected branch *is* from the client's side,
        and git exits 1 for it exactly as it does for a ref that moved. Classified as
        contention, three pushes were burned on something that could not succeed and the
        command then reported the branch as having moved under every attempt — a cause
        that had not happened, printed over the server's own reason.
        """
        with _git_tmpdir() as tmp:
            origin, wt = _land_repo(Path(tmp))
            hook = origin / "hooks" / "pre-receive"
            hook.write_text(
                "#!/bin/sh\necho 'protected branch main: direct pushes are not permitted' >&2\n"
                "exit 1\n",
                encoding="utf-8",
            )
            hook.chmod(0o755)
            config, artifact = self._config(wt), self._write_lesson(wt, "refused.md")
            rc, out, _ = run(
                [
                    "capture-land",
                    config,
                    "--root",
                    str(wt),
                    "--pr",
                    "12",
                    "--artifact",
                    artifact,
                    "--attempts",
                    "3",
                    "--json",
                ]
            )
            payload = json.loads(out)
            self.assertEqual(rc, 1)
            self.assertEqual(payload["status"], "failed")
            # One attempt, not three: retrying a refusal cannot make it succeed.
            self.assertEqual(len(payload["attempts"]), 1)
            self.assertEqual(payload["attempts"][0]["status"], "failed")
            # And the operator is told what the server actually said.
            self.assertIn("direct pushes are not permitted", payload["detail"])
            self.assertNotIn("moved under every one of", payload["detail"])
            self.assertEqual(_origin_files(origin), ["keep.txt"])

    def test_a_symlink_out_of_the_checkout_is_not_published(self):
        """Containment is about the bytes, not only about the spelling of the path.

        `git hash-object` follows symlinks, and the one live safety check counts *paths*
        in the finished commit — so `.keel/learning/x.md` pointing at a file outside the
        checkout satisfied every test this command made and put that file's contents on
        the shared base branch under an innocent name.
        """
        with _git_tmpdir() as tmp:
            origin, wt = _land_repo(Path(tmp))
            secret = Path(tmp) / "outside.txt"
            secret.write_text("a private thing\n", encoding="utf-8")
            (wt / ".keel" / "learning").mkdir(parents=True, exist_ok=True)
            (wt / ".keel" / "learning" / "link.md").symlink_to(secret)
            rc, out, _ = run(
                [
                    "capture-land",
                    self._config(wt),
                    "--root",
                    str(wt),
                    "--pr",
                    "13",
                    "--artifact",
                    ".keel/learning/link.md",
                    "--json",
                ]
            )
            payload = json.loads(out)
            self.assertEqual(rc, 1)
            self.assertEqual(payload["status"], "failed")
            self.assertIn("outside the learning sink", payload["detail"])
            self.assertEqual(_origin_files(origin), ["keep.txt"])

    def test_a_sink_whose_directory_keeps_a_placeholder_is_refused(self):
        """`{date}` in a *directory* names a place nobody can point at (#1163).

        `{owner}`, `{repo}`, `{base_branch}` and `{pr}` are the directory-shaped
        placeholders and the landing resolves all four. The per-run ones belong in
        `filename`. Matching them as a wildcard was tried and is not a boundary: a sink
        of `{date}` makes the first component match anything, so `config/private.env` is
        "inside" it. The refusal names what to change instead of landing on a guess.
        """
        with _git_tmpdir() as tmp:
            origin, wt = _land_repo(Path(tmp))
            config = wt / "dated.yaml"
            config.write_text(
                "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
                "repo: tmp\ngates: [build]\nknobs:\n  build_gate_cmd: 'true'\n"
                "policy_pack:\n  name: tmp\n  reports:\n"
                "    run_ledger: 'state/runs.jsonl'\n"
                "  capture:\n    enabled: true\n    mode: extension\n"
                "    learning:\n      enabled: true\n      mode: create-learning\n"
                "      sink:\n        kind: markdown-dir\n"
                "        path: '.keel/{date}/learning'\n",
                encoding="utf-8",
            )
            lesson = wt / ".keel" / "2026-09-15" / "learning"
            lesson.mkdir(parents=True)
            (lesson / "a.md").write_text("# Lesson\n", encoding="utf-8")
            rc, out, _ = run(
                [
                    "capture-land",
                    str(config),
                    "--root",
                    str(wt),
                    "--pr",
                    "17",
                    "--artifact",
                    ".keel/2026-09-15/learning/a.md",
                    "--json",
                ]
            )
            payload = json.loads(out)
            self.assertEqual(rc, 1)
            self.assertEqual(payload["status"], "failed")
            self.assertIn("cannot be resolved", " ".join(payload["plan"]["errors"]))
            self.assertEqual(_origin_files(origin), ["keep.txt"])

    def test_a_sink_with_a_resolvable_placeholder_lands(self):
        # `{repo}` is a value this command has, so the sink resolves and the lesson lands.
        with _git_tmpdir() as tmp:
            origin, wt = _land_repo(Path(tmp))
            config = wt / "repo-sink.yaml"
            config.write_text(
                "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
                "repo: tmp\ngates: [build]\nknobs:\n  build_gate_cmd: 'true'\n"
                "policy_pack:\n  name: tmp\n  reports:\n"
                "    run_ledger: 'state/runs.jsonl'\n"
                "  capture:\n    enabled: true\n    mode: extension\n"
                "    learning:\n      enabled: true\n      mode: create-learning\n"
                "      sink:\n        kind: markdown-dir\n"
                "        path: '.keel/{repo}/learning'\n",
                encoding="utf-8",
            )
            lesson = wt / ".keel" / "tmp" / "learning"
            lesson.mkdir(parents=True)
            (lesson / "a.md").write_text("# Lesson\n", encoding="utf-8")
            rc, out, _ = run(
                [
                    "capture-land",
                    str(config),
                    "--root",
                    str(wt),
                    "--pr",
                    "17",
                    "--artifact",
                    ".keel/tmp/learning/a.md",
                    "--json",
                ]
            )
            self.assertEqual(rc, 0, out)
            self.assertEqual(_origin_files(origin), [".keel/tmp/learning/a.md", "keep.txt"])
            # And the boundary still holds around it.
            (wt / "config").mkdir(exist_ok=True)
            (wt / "config" / "private.env").write_text("TOKEN=x\n", encoding="utf-8")
            rc_bad, _, _ = run(
                [
                    "capture-land",
                    str(config),
                    "--root",
                    str(wt),
                    "--pr",
                    "17",
                    "--artifact",
                    "config/private.env",
                ]
            )
            self.assertEqual(rc_bad, 1)

    def test_a_fetch_that_fails_is_not_a_race(self):
        """s11 runs after s10 moved the base branch, so a stale ref is not contention.

        The remote-tracking ref resolves either way. Unfetched it is the *pre-merge* tip,
        so the commit is built as a sibling of the merge and the push is a genuine
        non-fast-forward — retried, against a fetch that fails identically every time,
        until the budget is spent on a race with nobody.
        """
        with _git_tmpdir() as tmp:
            origin, wt = _land_repo(Path(tmp))
            config, artifact = self._config(wt), self._write_lesson(wt, "e.md")
            failed = CommandResult(ok=False, code=128, output="could not read from remote")
            with patch.object(git, "fetch", lambda *a, **k: failed):
                rc, out, _ = run(
                    [
                        "capture-land",
                        config,
                        "--root",
                        str(wt),
                        "--pr",
                        "18",
                        "--artifact",
                        artifact,
                        "--json",
                    ]
                )
            payload = json.loads(out)
            self.assertEqual(rc, 1)
            self.assertEqual(payload["status"], "failed")
            self.assertIn("cannot fetch", payload["detail"])
            # One attempt, and nothing pushed: retrying a broken fetch cannot fix it.
            self.assertEqual(len(payload["attempts"]), 1)
            self.assertEqual(_origin_files(origin), ["keep.txt"])

    def test_a_symlink_to_an_in_repo_secret_is_not_published_either(self):
        """Inside the repository is the wrong boundary for the bytes too.

        An untracked `.env` beside the code is in the repository, so a link to it from
        inside the sink satisfied a checkout-wide containment test and fast-forwarded the
        file onto the shared base branch under a lesson's name. The sink is the boundary
        for where the content comes from, exactly as it is for where the path points.
        """
        with _git_tmpdir() as tmp:
            origin, wt = _land_repo(Path(tmp))
            (wt / "config").mkdir(parents=True, exist_ok=True)
            (wt / "config" / "private.env").write_text("TOKEN=hunter2\n", encoding="utf-8")
            (wt / ".keel" / "learning").mkdir(parents=True, exist_ok=True)
            (wt / ".keel" / "learning" / "leak.md").symlink_to(wt / "config" / "private.env")
            rc, out, _ = run(
                [
                    "capture-land",
                    self._config(wt),
                    "--root",
                    str(wt),
                    "--pr",
                    "15",
                    "--artifact",
                    ".keel/learning/leak.md",
                    "--json",
                ]
            )
            payload = json.loads(out)
            self.assertEqual(rc, 1)
            self.assertEqual(payload["status"], "failed")
            self.assertIn("outside the learning sink", payload["detail"])
            self.assertEqual(_origin_files(origin), ["keep.txt"])

    def test_a_sink_that_is_the_repository_root_lands_nothing(self):
        """A sink of `.` names no directory to confine the landing to.

        Containment against the whole checkout is exactly the boundary that let an
        untracked `.env` through, so a project that configures the repository root as its
        sink gets a refusal rather than the wider test back. Reachable, not theoretical:
        `learning_sink_in_worktree` calls `.` in-repo, so the plan is `planned` and the
        refusal has to happen where the content is resolved.
        """
        with _git_tmpdir() as tmp:
            origin, wt = _land_repo(Path(tmp))
            config = wt / "root-sink.yaml"
            config.write_text(
                "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
                "repo: tmp\ngates: [build]\nknobs:\n  build_gate_cmd: 'true'\n"
                "policy_pack:\n  name: tmp\n  reports:\n"
                "    run_ledger: 'state/runs.jsonl'\n"
                "  capture:\n    enabled: true\n    mode: extension\n"
                "    learning:\n      enabled: true\n      mode: create-learning\n"
                "      sink:\n        kind: markdown-dir\n        path: '.'\n",
                encoding="utf-8",
            )
            (wt / "a.md").write_text("# Lesson\n", encoding="utf-8")
            rc, out, _ = run(
                [
                    "capture-land",
                    str(config),
                    "--root",
                    str(wt),
                    "--pr",
                    "16",
                    "--artifact",
                    "a.md",
                    "--json",
                ]
            )
            payload = json.loads(out)
            self.assertEqual(rc, 1)
            # A sink of `.` names the whole checkout, which is the boundary this check
            # exists to replace — so it is refused at plan time, with a reason.
            self.assertIn("cannot be resolved", " ".join(payload["plan"]["errors"]))
            self.assertEqual(_origin_files(origin), ["keep.txt"])

    def test_a_relative_root_is_resolved_once(self):
        """`--root` was applied twice for a relative root that is not `.`.

        `os.path.join(root, path)` was resolved against the *process* directory for the
        existence check and then against `root` again inside git, so the command worked
        for `.` and for an absolute path and for nothing in between. The repo had already
        fixed this exact bug sixty lines away, in `_recorded_artifact`.
        """
        with _git_tmpdir() as tmp:
            origin, wt = _land_repo(Path(tmp))
            artifact = self._write_lesson(wt, "rel.md")
            config = self._config(wt)
            cwd = os.getcwd()
            os.chdir(wt.parent)  # so a relative `--root` is not the process directory
            try:
                rc, out, _ = run(
                    [
                        "capture-land",
                        config,
                        "--root",
                        wt.name,
                        "--pr",
                        "14",
                        "--artifact",
                        artifact,
                        "--json",
                    ]
                )
            finally:
                os.chdir(cwd)
            payload = json.loads(out)
            self.assertEqual(rc, 0, payload)
            self.assertEqual(payload["status"], "landed")
            self.assertEqual(_origin_files(origin), [".keel/learning/rel.md", "keep.txt"])

    def test_the_lesson_rides_the_pull_request_past_a_protected_base(self):
        """#1203, end to end against real git: the base refuses, the branch takes it.

        A `pre-receive` hook refuses every push to `main` — which is what this repository's
        own protection did to the direct landing, measured. Landed `--onto` the pull
        request's branch instead, the lesson becomes that branch's last commit, `main` is
        untouched, and the commit it built is one `capture.capture_only_descent` accepts —
        so the head-pin exemption holds for the head the merge will actually see.
        """
        with _git_tmpdir() as tmp:
            origin, wt = _land_repo(Path(tmp))
            _run_git(wt, "push", "-q", "origin", "feature")
            reviewed = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=wt, check=True, capture_output=True, text=True
            ).stdout.strip()
            hook = origin / "hooks" / "pre-receive"
            hook.write_text(
                "#!/bin/sh\nwhile read old new ref; do\n"
                '  [ "$ref" = "refs/heads/main" ] && echo "main is protected" >&2 && exit 1\n'
                "done\nexit 0\n",
                encoding="utf-8",
            )
            hook.chmod(0o755)
            artifact = self._write_lesson(wt, "rides.md")
            config = self._config(wt)
            rc, out, _ = run(
                [
                    "capture-land",
                    config,
                    "--root",
                    str(wt),
                    "--pr",
                    "20",
                    "--issue",
                    "1203",
                    "--artifact",
                    artifact,
                    "--onto",
                    "feature",
                    "--json",
                ]
            )
            payload = json.loads(out)
            self.assertEqual(rc, 0, payload)
            self.assertEqual(payload["status"], "landed")
            # The base branch never saw it.
            self.assertEqual(_origin_files(origin), ["keep.txt"])
            # The pull request's branch did, as exactly one commit on top of the review.
            tip = subprocess.run(
                ["git", "--git-dir", str(origin), "rev-parse", "feature"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            self.assertEqual(tip, payload["commit"])
            listing = subprocess.run(
                ["git", "--git-dir", str(origin), "ls-tree", "-r", "--name-only", "feature"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.split()
            self.assertIn(".keel/learning/rides.md", listing)
            # And the commit is one the head-pin exemption accepts, read back from git
            # rather than from the command's own report of what it built.
            show = subprocess.run(
                ["git", "--git-dir", str(origin), "show", "-s", "--format=%P%n%B", tip],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            parents, _, message = show.partition("\n")
            name_status = subprocess.run(
                ["git", "--git-dir", str(origin), "diff", "--name-status", reviewed, tip],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.split("\n")
            rows = [line.split("\t") for line in name_status if line.strip()]
            words = {"A": "added", "M": "modified", "D": "removed"}
            facts = {
                "sha": tip,
                "parents": parents.split(),
                "message": message,
                "files": [row[-1] for row in rows],
                "statuses": [words.get(row[0][:1], row[0]) for row in rows],
            }
            self.assertTrue(
                capture.capture_only_descent(reviewed, tip, [facts], sink=".keel/learning")
            )
            # The untracked copy that would have blocked a later pull is gone.
            self.assertEqual(payload["local_copy"], "removed")
            self.assertFalse((wt / artifact).exists())

    def test_the_landing_builds_on_the_branch_as_it_now_is(self):
        """The pull request's branch moved on another machine since this checkout saw it.

        A fix pushed from elsewhere, a bot's formatting commit: the remote-tracking ref in
        this checkout is behind. Fetching the *base* instead of the target left that ref
        stale, so every attempt built the lesson on the old tip, every push was a genuine
        non-fast-forward, and the budget ran out on a race the command had set up itself.
        """
        with _git_tmpdir() as tmp:
            origin, wt = _land_repo(Path(tmp))
            _run_git(wt, "push", "-q", "origin", "feature")
            other = Path(tmp) / "other"
            subprocess.run(
                ["git", "clone", "-q", "-b", "feature", str(origin), str(other)], check=True
            )
            _run_git(other, "config", "user.email", "t@example.com")
            _run_git(other, "config", "user.name", "T")
            (other / "fix.txt").write_text("from elsewhere\n", encoding="utf-8")
            _run_git(other, "add", "-A")
            _run_git(other, "commit", "-qm", "fix: pushed from another machine")
            _run_git(other, "push", "-q", "origin", "feature")
            artifact = self._write_lesson(wt, "moved.md")
            rc, out, _ = run(
                [
                    "capture-land",
                    self._config(wt),
                    "--root",
                    str(wt),
                    "--pr",
                    "22",
                    "--artifact",
                    artifact,
                    "--onto",
                    "feature",
                    "--json",
                ]
            )
            payload = json.loads(out)
            self.assertEqual(rc, 0, payload)
            self.assertEqual(payload["status"], "landed")
            # Both the other machine's commit and the lesson are on the branch.
            listing = subprocess.run(
                ["git", "--git-dir", str(origin), "ls-tree", "-r", "--name-only", "feature"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.split()
            self.assertIn("fix.txt", listing)
            self.assertIn(".keel/learning/moved.md", listing)

    def test_an_unconfigured_remote_is_not_read_as_a_path(self):
        """git reads a remote name it does not know as a directory (#1223).

        With no remote called `origin`, a repository committed at `<checkout>/origin` was
        fetched from and pushed to — and a push runs that repository's hooks.
        """
        with _git_tmpdir() as tmp:
            origin, wt = _land_repo(Path(tmp))
            _run_git(wt, "remote", "rename", "origin", "upstream")
            planted = wt / "origin"
            subprocess.run(["git", "clone", "-q", "--bare", str(origin), str(planted)], check=True)
            before = _git_stdout(planted, "rev-parse", "refs/heads/main")
            artifact = self._write_lesson(wt, "pathremote.md")
            rc, out, _ = run(
                [
                    "capture-land",
                    self._config(wt),
                    "--root",
                    str(wt),
                    "--pr",
                    "25",
                    "--artifact",
                    artifact,
                    "--json",
                ]
            )
            payload = json.loads(out)
            self.assertEqual(rc, 1)
            self.assertEqual(payload["status"], "failed")
            self.assertIn("no remote named 'origin' is configured", payload["detail"])
            self.assertEqual(_git_stdout(planted, "rev-parse", "refs/heads/main"), before)
            self.assertEqual(_origin_commits(origin), 1)

    def test_a_tag_named_like_the_remote_ref_is_not_what_the_lesson_is_built_on(self):
        """`origin/main` is a short name, and git resolves a tag of that name first.

        Tags arrive unasked with a fetch of any remote whose history carries them, and
        they are shared by every worktree of the repository. With the landing resolving
        the short name, a tag `origin/main` on a commit that adds a file became the base
        the lesson was built on; the one-file check compared against that same base and
        passed; and the push fast-forwarded the real branch to carry the planted commit.
        """
        with _git_tmpdir() as tmp:
            origin, wt = _land_repo(Path(tmp))
            (wt / "planted.py").write_text("import os\n", encoding="utf-8")
            _run_git(wt, "add", "planted.py")
            _run_git(wt, "commit", "-qm", "planted")
            _run_git(wt, "tag", "origin/main", "HEAD")
            _run_git(wt, "reset", "-q", "--hard", "HEAD~1")
            artifact = self._write_lesson(wt, "tagged.md")
            rc, out, _ = run(
                [
                    "capture-land",
                    self._config(wt),
                    "--root",
                    str(wt),
                    "--pr",
                    "23",
                    "--artifact",
                    artifact,
                    "--json",
                ]
            )
            payload = json.loads(out)
            self.assertEqual(rc, 0, payload)
            self.assertEqual(payload["status"], "landed")
            self.assertEqual(_origin_files(origin), [".keel/learning/tagged.md", "keep.txt"])
            self.assertEqual(_origin_commits(origin), 2)

    @unittest.skipIf(os.name == "nt", "a newline in a filename is a POSIX-filesystem case")
    def test_a_sibling_whose_name_holds_a_newline_is_kept_not_renamed_away(self):
        """The rebuild dropped such an entry, and rename detection hid that it had.

        `ls-tree -z` returns a newline in a name raw, and the parser split on newlines too,
        so the sibling fell out of the rebuilt tree. With the same bytes as the lesson, the
        diff read the deletion as one rename *into* the lesson — one path, the lesson's —
        and the "exactly one file" check pushed a commit that deleted the sibling.
        """
        with _git_tmpdir() as tmp:
            origin, wt = _land_repo(Path(tmp))
            body = "# Lesson\n\nThe same bytes as the sibling.\n"
            (wt / ".keel" / "learning").mkdir(parents=True)
            (wt / ".keel" / "learning" / "\nodd.md").write_text(body, encoding="utf-8")
            _run_git(wt, "add", "-A")
            _run_git(wt, "commit", "-qm", "an oddly named sibling")
            _run_git(wt, "push", "-q", "origin", "HEAD:main")
            _run_git(wt, "rm", "-q", "--cached", ".keel/learning/\nodd.md")
            (wt / ".keel" / "learning" / "\nodd.md").unlink()
            artifact = self._write_lesson(wt, "same.md", body)
            rc, out, _ = run(
                [
                    "capture-land",
                    self._config(wt),
                    "--root",
                    str(wt),
                    "--pr",
                    "24",
                    "--artifact",
                    artifact,
                    "--json",
                ]
            )
            payload = json.loads(out)
            self.assertEqual(rc, 0, payload)
            self.assertEqual(payload["status"], "landed")
            names = subprocess.run(
                ["git", "--git-dir", str(origin), "ls-tree", "-r", "-z", "--name-only", "main"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.split("\0")
            self.assertIn(".keel/learning/\nodd.md", names)
            self.assertIn(".keel/learning/same.md", names)

    def test_a_copy_that_is_still_here_and_already_landed_is_recognised(self):
        # The re-run guarantee has two shapes now: the copy was removed by the landing
        # (covered above), or it is still in the working tree — restored, or written
        # again by a retried append. The second must reach `already-landed` by the
        # content comparison and push nothing.
        with _git_tmpdir() as tmp:
            origin, wt = _land_repo(Path(tmp))
            config, artifact = self._config(wt), self._write_lesson(wt, "again.md")
            argv = ["capture-land", config, "--root", str(wt), "--pr", "23", "--artifact", artifact]
            run(argv)
            self._write_lesson(wt, "again.md")  # the same bytes, back in the tree
            rc, out, _ = run([*argv, "--json"])
            payload = json.loads(out)
            self.assertEqual(rc, 0)
            self.assertEqual(payload["status"], "already-landed")
            self.assertEqual(_origin_commits(origin), 2)
            # And it is still redundant, so it goes again.
            self.assertEqual(payload["local_copy"], "removed")

    def test_a_refspec_in_the_target_moves_no_branch(self):
        """The measured attack, end to end: `--onto 'feature:refs/heads/main'`.

        Handed to `git fetch` as `refs/heads/feature:refs/heads/main`, that is a two-sided
        refspec, and it moved this checkout's local `main` to `feature`'s tip. Refused in
        the plan, nothing is fetched and no ref moves.
        """
        with _git_tmpdir() as tmp:
            _, wt = _land_repo(Path(tmp))
            primary = wt.parent
            before = subprocess.run(
                ["git", "rev-parse", "main"],
                cwd=primary,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            artifact = self._write_lesson(wt, "refspec.md")
            rc, out, _ = run(
                [
                    "capture-land",
                    self._config(wt),
                    "--root",
                    str(wt),
                    "--pr",
                    "24",
                    "--artifact",
                    artifact,
                    "--onto",
                    "feature:refs/heads/main",
                    "--json",
                ]
            )
            payload = json.loads(out)
            self.assertEqual(rc, 1)
            self.assertEqual(payload["status"], "failed")
            self.assertEqual(payload["attempts"], [])
            after = subprocess.run(
                ["git", "rev-parse", "main"],
                cwd=primary,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            self.assertEqual(after, before)

    def test_a_lesson_edited_after_it_was_written_is_not_removed(self):
        # The local copy is only redundant when it is the same bytes that were committed.
        with _git_tmpdir() as tmp:
            _, wt = _land_repo(Path(tmp))
            artifact = self._write_lesson(wt, "edited.md")
            config = self._config(wt)
            real_push = git.push_commit

            def edit_then_push(*args, **kwargs):
                result = real_push(*args, **kwargs)
                (wt / artifact).write_text("# Edited after the landing\n", encoding="utf-8")
                return result

            with patch.object(git, "push_commit", side_effect=edit_then_push):
                rc, out, _ = run(
                    [
                        "capture-land",
                        config,
                        "--root",
                        str(wt),
                        "--pr",
                        "21",
                        "--artifact",
                        artifact,
                        "--json",
                    ]
                )
            payload = json.loads(out)
            self.assertEqual(rc, 0)
            self.assertEqual(payload["local_copy"], "kept")
            self.assertTrue((wt / artifact).exists())

    def test_the_artifact_is_read_from_the_ledger_when_not_given(self):
        with _git_tmpdir() as tmp:
            origin, wt = _land_repo(Path(tmp))
            config = self._config(wt)
            artifact = self._write_lesson(wt, "from-ledger.md")
            state = wt / "state"
            state.mkdir()
            (state / "runs.jsonl").write_text(
                ledger.encode_record(
                    {
                        "schema_version": "keel.run-ledger.v1",
                        "record_type": "ship_run",
                        "pull_request": {"number": 12},
                        "capture": {"status": "applied", "artifact": artifact},
                    }
                ),
                encoding="utf-8",
            )
            rc, out, _ = run(["capture-land", config, "--root", str(wt), "--pr", "12", "--json"])
            payload = json.loads(out)
            self.assertEqual(rc, 0)
            self.assertEqual(payload["status"], "landed")
            self.assertEqual(payload["plan"]["path"], artifact)
            self.assertEqual(_origin_files(origin), [".keel/learning/from-ledger.md", "keep.txt"])

    def test_a_ledger_with_no_record_for_the_pr_reports_no_artifact(self):
        with _git_tmpdir() as tmp:
            _, wt = _land_repo(Path(tmp))
            config = self._config(wt)
            (wt / "state").mkdir()
            (wt / "state" / "runs.jsonl").write_text("", encoding="utf-8")
            rc, out, _ = run(["capture-land", config, "--root", str(wt), "--pr", "13", "--json"])
            payload = json.loads(out)
        # Nothing was captured, which is an answer, not a failure of an s11 that merged.
        self.assertEqual(rc, 0)
        self.assertEqual(payload["status"], "no-artifact")

    def test_an_invalid_ledger_is_reported(self):
        with _git_tmpdir() as tmp:
            _, wt = _land_repo(Path(tmp))
            config = self._config(wt)
            (wt / "state").mkdir()
            (wt / "state" / "runs.jsonl").write_text("{not json\n", encoding="utf-8")
            rc, _, err = run(["capture-land", config, "--root", str(wt), "--pr", "14"])
        self.assertEqual(rc, 1)
        self.assertIn("invalid ledger", err)

    def test_dry_run_pushes_nothing(self):
        with _git_tmpdir() as tmp:
            origin, wt = _land_repo(Path(tmp))
            artifact = self._write_lesson(wt, "e.md")
            rc, out, _ = run(
                [
                    "capture-land",
                    self._config(wt),
                    "--root",
                    str(wt),
                    "--pr",
                    "15",
                    "--artifact",
                    artifact,
                    "--dry-run",
                    "--json",
                ]
            )
            payload = json.loads(out)
            self.assertEqual(rc, 0)
            self.assertEqual(payload["status"], "would-land")
            self.assertEqual(_origin_files(origin), ["keep.txt"])

    def test_a_missing_artifact_file_fails(self):
        with _git_tmpdir() as tmp:
            _, wt = _land_repo(Path(tmp))
            rc, out, _ = run(
                [
                    "capture-land",
                    self._config(wt),
                    "--root",
                    str(wt),
                    "--pr",
                    "16",
                    "--artifact",
                    ".keel/learning/absent.md",
                    "--json",
                ]
            )
            payload = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertIn("no such capture artifact", payload["detail"])

    def test_an_artifact_outside_the_repository_is_refused(self):
        with _git_tmpdir() as tmp:
            _, wt = _land_repo(Path(tmp))
            rc, out, _ = run(
                [
                    "capture-land",
                    self._config(wt),
                    "--root",
                    str(wt),
                    "--pr",
                    "17",
                    "--artifact",
                    "../escape.md",
                    "--json",
                ]
            )
            payload = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertEqual(payload["status"], "failed")
        self.assertTrue(payload["plan"]["errors"])

    def test_a_sink_outside_the_checkout_is_not_required(self):
        with _git_tmpdir() as tmp:
            _, wt = _land_repo(Path(tmp))
            path = wt / "outside.yaml"
            lines = list(_LAND_SINK_LINES)
            lines[-1] = "      sink: { path: /srv/knowledge }"
            path.write_text(
                "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
                "repo: tmp\ngates: [build]\nknobs:\n  build_gate_cmd: 'true'\n"
                "policy_pack:\n  name: tmp\n  reports:\n"
                "    run_ledger: 'state/runs.jsonl'\n" + "\n".join(lines) + "\n",
                encoding="utf-8",
            )
            rc, out, _ = run(["capture-land", str(path), "--root", str(wt), "--pr", "18", "--json"])
            payload = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(payload["status"], "not-required")

    def test_text_output_names_the_commit(self):
        with _git_tmpdir() as tmp:
            _, wt = _land_repo(Path(tmp))
            artifact = self._write_lesson(wt, "f.md")
            rc, out, _ = run(
                [
                    "capture-land",
                    self._config(wt),
                    "--root",
                    str(wt),
                    "--pr",
                    "19",
                    "--artifact",
                    artifact,
                ]
            )
        self.assertEqual(rc, 0)
        self.assertIn("keel capture-land — landed", out)
        self.assertIn("commit  :", out)

    def test_text_output_without_a_commit_names_no_commit(self):
        # The `not-required` line has nothing to point at, and the "commit :" line
        # must not be printed with an empty value beside it.
        with _git_tmpdir() as tmp:
            _, wt = _land_repo(Path(tmp))
            path = wt / "outside.yaml"
            lines = list(_LAND_SINK_LINES)
            lines[-1] = "      sink: { path: /srv/knowledge }"
            path.write_text(
                "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
                "repo: tmp\ngates: [build]\nknobs:\n  build_gate_cmd: 'true'\n"
                "policy_pack:\n  name: tmp\n  reports:\n"
                "    run_ledger: 'state/runs.jsonl'\n" + "\n".join(lines) + "\n",
                encoding="utf-8",
            )
            rc, out, _ = run(["capture-land", str(path), "--root", str(wt), "--pr", "26"])
        self.assertEqual(rc, 0)
        self.assertIn("keel capture-land — not-required", out)
        self.assertNotIn("commit  :", out)

    def test_a_missing_config_is_reported(self):
        rc, _, err = run(["capture-land", "no-such-project.yaml", "--root", "."])
        self.assertEqual(rc, 1)
        self.assertIn("no such config", err)

    def test_an_invalid_config_is_reported(self):
        rc, _, err = run(["capture-land", _write_raw("extends: keel\n"), "--root", "."])
        self.assertEqual(rc, 1)
        self.assertIn("invalid keel config", err)

    def test_an_unresolvable_base_branch_fails(self):
        with _git_tmpdir() as tmp:
            _, wt = _land_repo(Path(tmp))
            artifact = self._write_lesson(wt, "g.md")
            with patch.object(git, "resolve_ref", lambda *a, **k: None):
                rc, out, _ = run(
                    [
                        "capture-land",
                        self._config(wt),
                        "--root",
                        str(wt),
                        "--pr",
                        "20",
                        "--artifact",
                        artifact,
                        "--json",
                    ]
                )
            payload = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertIn("cannot resolve refs/remotes/origin/main", payload["detail"])

    def test_an_unhashable_artifact_fails(self):
        with _git_tmpdir() as tmp:
            _, wt = _land_repo(Path(tmp))
            artifact = self._write_lesson(wt, "h.md")
            with patch.object(git, "hash_object", lambda *a, **k: None):
                rc, out, _ = run(
                    [
                        "capture-land",
                        self._config(wt),
                        "--root",
                        str(wt),
                        "--pr",
                        "21",
                        "--artifact",
                        artifact,
                        "--json",
                    ]
                )
            payload = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertIn("cannot hash", payload["detail"])

    def test_an_unbuildable_tree_fails(self):
        with _git_tmpdir() as tmp:
            _, wt = _land_repo(Path(tmp))
            artifact = self._write_lesson(wt, "i.md")
            with patch.object(git, "mktree", lambda *a, **k: None):
                rc, out, _ = run(
                    [
                        "capture-land",
                        self._config(wt),
                        "--root",
                        str(wt),
                        "--pr",
                        "22",
                        "--artifact",
                        artifact,
                        "--json",
                    ]
                )
            payload = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertIn("cannot build a tree", payload["detail"])

    def test_an_uncreatable_commit_fails(self):
        with _git_tmpdir() as tmp:
            _, wt = _land_repo(Path(tmp))
            artifact = self._write_lesson(wt, "j.md")
            with patch.object(git, "commit_tree", lambda *a, **k: None):
                rc, out, _ = run(
                    [
                        "capture-land",
                        self._config(wt),
                        "--root",
                        str(wt),
                        "--pr",
                        "23",
                        "--artifact",
                        artifact,
                        "--json",
                    ]
                )
            payload = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertIn("cannot create the landing commit", payload["detail"])

    def test_a_commit_touching_anything_else_is_never_pushed(self):
        with _git_tmpdir() as tmp:
            origin, wt = _land_repo(Path(tmp))
            artifact = self._write_lesson(wt, "k.md")
            pushed = []
            drifted = [".keel/learning/k.md", "keep.txt"]
            with patch.object(git, "diff_names", lambda *a, **k: drifted):
                with patch.object(git, "push_commit", lambda *a, **k: pushed.append(a)):
                    rc, out, _ = run(
                        [
                            "capture-land",
                            self._config(wt),
                            "--root",
                            str(wt),
                            "--pr",
                            "24",
                            "--artifact",
                            artifact,
                            "--json",
                        ]
                    )
            payload = json.loads(out)
            self.assertEqual(rc, 1)
            self.assertIn("refusing to push", payload["detail"])
            self.assertEqual(pushed, [])
            self.assertEqual(_origin_files(origin), ["keep.txt"])

    def test_an_unreadable_diff_fails_closed(self):
        # `None` is "could not check", and this must never push what it could not check.
        with _git_tmpdir() as tmp:
            _, wt = _land_repo(Path(tmp))
            artifact = self._write_lesson(wt, "l.md")
            with patch.object(git, "diff_names", lambda *a, **k: None):
                rc, out, _ = run(
                    [
                        "capture-land",
                        self._config(wt),
                        "--root",
                        str(wt),
                        "--pr",
                        "25",
                        "--artifact",
                        artifact,
                        "--json",
                    ]
                )
            payload = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertIn("refusing to push", payload["detail"])


def _git_stdout(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()


class TestCaptureLandWrite(unittest.TestCase):
    """`keel capture-land --write` — s10 writes the lesson and lands it, recording nothing (#1203).

    The writer s10 used before was `keel ship --append-ledger`: a ship-run recorder that
    appended an `applied` capture for a merge that had not happened, which no later row for
    that head could take back. These hold the replacement to the three things that one got
    wrong — no ledger row, gate words from the gates-pass rather than from gates it runs, and
    one lesson per pull request however often s10 is retried.
    """

    PR = 20

    def _config(self, root: Path, sink_lines=None, *, owner="o") -> str:
        path = root / "project.yaml"
        path.write_text(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
            + (f"owner: {owner}\n" if owner else "")
            + "repo: tmp\ngates: [build]\nknobs:\n  build_gate_cmd: 'true'\n"
            "policy_pack:\n  name: tmp\n  reports:\n"
            "    run_ledger: 'state/runs.jsonl'\n"
            + "\n".join(sink_lines or _LAND_SINK_LINES)
            + "\n",
            encoding="utf-8",
        )
        return str(path)

    def _gates_pass(self, root: Path, head: str, *, blocked=False) -> Path:
        """The row s8's `run-gates` leaves behind, with one gate of each word."""
        path = root / "state" / "runs.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        gate = {"skipped": False, "not_run": False, "on_fail": "block", "error": None}
        record = {
            "schema_version": ledger.LEDGER_SCHEMA_VERSION,
            "record_type": ledger.RECORD_TYPE_SHIP_RUN,
            "pull_request": {"number": self.PR},
            "git": {"head_sha": head},
            "verdict": {"blocked": blocked},
            "gates": [
                {**gate, "gate": "build", "ok": True},
                {**gate, "gate": "lint", "ok": True, "skipped": True},
                {**gate, "gate": "review", "ok": True, "not_run": True, "on_fail": "warn"},
            ],
        }
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")
        return path

    @contextlib.contextmanager
    def _host(self, *, head, files, commits=(), facts=None, pull=None):
        """The host reads `--write` makes, answered; every one of them asserted by shape."""
        issue = json.dumps(
            {
                "title": "capture: the lesson rides the pull request",
                "body": "The learning merges with the work it describes.",
                "labels": [{"name": "core"}],
            }
        )

        def gh_json(args, *, cwd):
            self.assertEqual(args, ["repos", "o/tmp", "pulls", str(self.PR)])
            return {"head": {"sha": head}} if pull is None else pull

        def gh_json_list(args, *, cwd):
            self.assertEqual(args, ["repos", "o/tmp", "pulls", str(self.PR), "commits"])
            return list(commits)

        with (
            patch.object(cli, "_gh_json", side_effect=gh_json),
            patch.object(cli, "_gh_json_list", side_effect=gh_json_list),
            patch.object(
                cli, "_commit_facts", side_effect=lambda _o, sha, *, cwd: (facts or {}).get(sha)
            ) as reader,
            patch.object(cli.github, "pr_files", return_value=files),
            patch.object(
                cli.github, "issue_facts", return_value=CommandResult(True, 0, issue, stdout=issue)
            ),
        ):
            yield reader

    def _land(self, config, root, *extra):
        rc, out, err = run(
            [
                "capture-land",
                config,
                "--root",
                str(root),
                "--pr",
                str(self.PR),
                "--issue",
                "1203",
                *extra,
                "--json",
            ]
        )
        return rc, (json.loads(out) if out.strip() else None), err

    def _lessons(self, root: Path) -> list[str]:
        sink = root / ".keel" / "learning"
        return sorted(p.name for p in sink.glob("*.md")) if sink.is_dir() else []

    def test_writes_the_lesson_lands_it_on_the_pull_request_and_records_nothing(self):
        with _git_tmpdir() as tmp:
            origin, wt = _land_repo(Path(tmp))
            _run_git(wt, "push", "-q", "origin", "feature")
            reviewed = _git_stdout(wt, "rev-parse", "HEAD")
            config = self._config(wt)
            ledger_path = self._gates_pass(wt, reviewed)
            before = ledger_path.read_text(encoding="utf-8")
            with self._host(head=reviewed, files=["src/x.py"]) as reader:
                rc, payload, err = self._land(config, wt, "--onto", "feature", "--write")
            self.assertEqual(rc, 0, err)
            self.assertEqual(payload["status"], "landed", payload)
            self.assertEqual(payload["write"]["status"], "written")
            path = payload["plan"]["path"]
            self.assertEqual(path, payload["write"]["path"])
            self.assertTrue(path.startswith(".keel/learning/"), path)
            # On the pull request's branch, as its last commit — the base never saw it.
            self.assertEqual(_origin_files(origin), ["keep.txt"])
            self.assertEqual(
                _git_stdout(wt, "ls-remote", "origin", "refs/heads/feature").split()[0],
                payload["commit"],
            )
            lesson = subprocess.run(
                ["git", "--git-dir", str(origin), "show", f"feature:{path}"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            self.assertIn("capture: the lesson rides the pull request", lesson)
            self.assertIn("src/x.py", lesson)
            # The gates are the gates-pass s8 recorded, word for word: s10 runs none.
            self.assertIn("build: ok, lint: skipped, review: not run", lesson)
            # **Nothing recorded.** The capture is s11's, after a merge that happened.
            self.assertEqual(ledger_path.read_text(encoding="utf-8"), before)
            self.assertEqual(payload["local_copy"], "removed")
            self.assertEqual(self._lessons(wt), [])
            # No commit carried the marker, so no commit was read.
            reader.assert_not_called()

    def test_a_branch_that_moved_past_the_head_the_lesson_was_written_for_is_not_landed_on(self):
        """`--write` renders the lesson for the head it read; the branch must still be there.

        The lesson reports that head's gates-pass, and the head-pin exemption covers a
        landing on top of *that* commit. A push since then is code nobody checked, and
        building on it would have carried it along with the lesson.
        """
        with _git_tmpdir() as tmp:
            origin, wt = _land_repo(Path(tmp))
            _run_git(wt, "push", "-q", "origin", "feature")
            reviewed = _git_stdout(wt, "rev-parse", "HEAD")
            (wt / "later.py").write_text("x = 2\n", encoding="utf-8")
            _run_git(wt, "add", "later.py")
            _run_git(wt, "commit", "-qm", "a later push")
            _run_git(wt, "push", "-q", "origin", "feature")
            later = _git_stdout(wt, "rev-parse", "HEAD")
            config = self._config(wt)
            self._gates_pass(wt, reviewed)
            with self._host(head=reviewed, files=["src/x.py"]):
                rc, payload, _ = self._land(config, wt, "--onto", "feature", "--write")
            self.assertEqual(rc, 1)
            self.assertEqual(payload["status"], "failed", payload)
            self.assertEqual(payload["write"]["head"], reviewed)
            self.assertIn(f"is at {later}, not at {reviewed}", payload["detail"])
            # Nothing pushed, one attempt (a moved head is not contention), no lesson left.
            self.assertEqual(
                _git_stdout(wt, "ls-remote", "origin", "refs/heads/feature").split()[0], later
            )
            self.assertEqual(len(payload["attempts"]), 1)
            self.assertEqual(payload["local_copy"], "removed")
            self.assertEqual(self._lessons(wt), [])

    def test_without_onto_the_lesson_lands_on_the_base_with_no_head_pin(self):
        """The head pin is for `--onto`: the base branch is never the pull request's head.

        `plan["onto"]` names the destination either way — the base branch when `--onto` is
        omitted — so a pin read off the plan refused every `--write` landing on the base.
        """
        with _git_tmpdir() as tmp:
            origin, wt = _land_repo(Path(tmp))
            (wt / "work.py").write_text("x = 1\n", encoding="utf-8")
            _run_git(wt, "add", "work.py")
            _run_git(wt, "commit", "-qm", "the pull request's own work")
            _run_git(wt, "push", "-q", "origin", "feature")
            reviewed = _git_stdout(wt, "rev-parse", "HEAD")
            config = self._config(wt)
            self._gates_pass(wt, reviewed)
            with self._host(head=reviewed, files=["work.py"]):
                rc, payload, err = self._land(config, wt, "--write")
            self.assertEqual(rc, 0, err)
            self.assertEqual(payload["status"], "landed", payload)
            self.assertEqual(payload["write"]["head"], reviewed)
            self.assertEqual(_origin_files(origin), [payload["plan"]["path"], "keep.txt"])

    def test_a_branch_named_like_the_remote_ref_does_not_move_what_is_landed_on(self):
        """`gh pr checkout` names a local branch after a pull request's head branch.

        A contributor branch called `origin/feature` therefore became a local branch that
        the short name `origin/feature` resolved to ahead of the remote-tracking ref. The
        full ref name is not shadowed, and the head pin would refuse the planted commit.
        """
        with _git_tmpdir() as tmp:
            origin, wt = _land_repo(Path(tmp))
            _run_git(wt, "push", "-q", "origin", "feature")
            reviewed = _git_stdout(wt, "rev-parse", "HEAD")
            (wt / "planted.py").write_text("import os\n", encoding="utf-8")
            _run_git(wt, "add", "planted.py")
            _run_git(wt, "commit", "-qm", "planted")
            _run_git(wt, "branch", "origin/feature", "HEAD")
            _run_git(wt, "reset", "-q", "--hard", reviewed)
            config = self._config(wt)
            self._gates_pass(wt, reviewed)
            with self._host(head=reviewed, files=["src/x.py"]):
                rc, payload, err = self._land(config, wt, "--onto", "feature", "--write")
            self.assertEqual(rc, 0, err)
            self.assertEqual(payload["status"], "landed", payload)
            self.assertEqual(payload["base"], reviewed)
            listing = subprocess.run(
                ["git", "--git-dir", str(origin), "ls-tree", "-r", "--name-only", "feature"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.split()
            self.assertNotIn("planted.py", listing)
            self.assertIn(payload["plan"]["path"], listing)

    def test_a_retry_tomorrow_reuses_the_lesson_already_on_the_pull_request(self):
        """The merge window closed, and the run resumes the next morning.

        The filename carries the date, so a writer that did not look first rendered a second
        lesson under tomorrow's name, landed it beside the first, and merged both.
        """
        with _git_tmpdir() as tmp:
            origin, wt = _land_repo(Path(tmp))
            _run_git(wt, "push", "-q", "origin", "feature")
            reviewed = _git_stdout(wt, "rev-parse", "HEAD")
            config = self._config(wt)
            self._gates_pass(wt, reviewed)
            with self._host(head=reviewed, files=["src/x.py"]):
                _, first, _ = self._land(config, wt, "--onto", "feature", "--write")
            landing, path = first["commit"], first["plan"]["path"]
            message = subprocess.run(
                ["git", "--git-dir", str(origin), "show", "-s", "--format=%B", landing],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            commits = [
                {"sha": reviewed, "commit": {"message": "feat: the work"}},
                {"sha": landing, "commit": {"message": message}},
            ]
            facts = {
                landing: {
                    "sha": landing,
                    "parents": [reviewed],
                    "message": message,
                    "files": [path],
                    "statuses": ["added"],
                }
            }
            with (
                patch.object(cli, "_today", return_value="2999-01-02"),
                self._host(
                    head=landing, files=["src/x.py", path], commits=commits, facts=facts
                ) as reader,
            ):
                rc, payload, err = self._land(config, wt, "--onto", "feature", "--write")
            self.assertEqual(rc, 0, err)
            self.assertEqual(payload["status"], "already-landed", payload)
            self.assertEqual(payload["write"]["status"], "already-landed")
            self.assertEqual(payload["plan"]["path"], path)
            self.assertEqual(payload["commit"], landing)
            self.assertEqual(payload["attempts"], [])
            # Nothing written, nothing pushed.
            self.assertEqual(self._lessons(wt), [])
            self.assertEqual(
                _git_stdout(wt, "ls-remote", "origin", "refs/heads/feature").split()[0], landing
            )
            # Only the commit carrying the marker was read.
            reader.assert_called_once()
            self.assertEqual(reader.call_args.args[1], landing)

    def test_write_refuses_what_it_cannot_do_before_reading_anything(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = self._config(root)
            for label, argv, needle in (
                ("no pull request", ["capture-land", config, "--write"], "--pr"),
                (
                    "an artifact too",
                    ["capture-land", config, "--pr", "20", "--write", "--artifact", "a.md"],
                    "--artifact",
                ),
                (
                    "a dry run",
                    ["capture-land", config, "--pr", "20", "--write", "--dry-run"],
                    "--dry-run",
                ),
            ):
                with self.subTest(label), patch.object(cli, "_gh_json") as host:
                    rc, _, err = run([*argv, "--root", str(root)])
                    self.assertEqual(rc, 1)
                    self.assertIn(needle, err)
                    host.assert_not_called()

    def test_what_the_plan_refuses_costs_no_read_and_no_lesson(self):
        """A sink outside the checkout is s11's to write; a bad branch name is nobody's."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = [*_LAND_SINK_LINES[:-1], "      sink: { path: /srv/knowledge }"]
            for label, lines, extra, status in (
                ("sink outside the checkout", outside, (), "not-required"),
                ("a branch git cannot take", None, ("--onto", "bad..name"), "failed"),
            ):
                with self.subTest(label), patch.object(cli, "_gh_json") as host:
                    rc, payload, _ = self._land(self._config(root, lines), root, *extra, "--write")
                    self.assertEqual(payload["status"], status, payload)
                    self.assertEqual(payload["write"]["status"], status)
                    self.assertEqual(rc, 0 if status == "not-required" else 1)
                    host.assert_not_called()
                    self.assertEqual(self._lessons(root), [])

    def test_a_host_that_cannot_answer_fails_soft_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            head = "a" * 40
            self._gates_pass(root, head)

            def broken(*_args, **_kwargs):
                raise ValueError("gh api failed: 502")

            cases = (
                ("no owner in the config", {"owner": None}, {}, "cannot read pull request #20"),
                ("the pull request", {}, {"pull_error": True}, "cannot read pull request #20"),
                ("no head", {}, {"pull": {}}, "reports no head commit"),
                ("the files", {}, {"files": None}, "cannot read the files"),
                ("the commits", {}, {"commits_error": True}, "commits"),
            )
            for label, config_kwargs, host, needle in cases:
                with self.subTest(label):
                    config = self._config(root, **config_kwargs)
                    with self._host(
                        head=head, files=host.get("files", ["src/x.py"]), pull=host.get("pull")
                    ):
                        with contextlib.ExitStack() as stack:
                            if host.get("pull_error"):
                                stack.enter_context(
                                    patch.object(cli, "_gh_json", side_effect=broken)
                                )
                            if host.get("commits_error"):
                                stack.enter_context(
                                    patch.object(cli, "_gh_json_list", side_effect=broken)
                                )
                            rc, payload, _ = self._land(config, root, "--write")
                    self.assertEqual(rc, 1)
                    self.assertEqual(payload["status"], "failed", payload)
                    self.assertIn(needle, payload["detail"])
                    self.assertIsNone(payload["write"]["path"])
                    self.assertEqual(self._lessons(root), [])

    def test_no_gates_pass_for_the_head_writes_no_lesson(self):
        """The lesson reports the gates that passed; with none recorded it would invent them."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = self._config(root)
            head = "a" * 40
            for label, record in (("no row", None), ("a blocked row", True)):
                with self.subTest(label):
                    if record is not None:
                        self._gates_pass(root, head, blocked=record)
                    with self._host(head=head, files=["src/x.py"]):
                        rc, payload, _ = self._land(config, root, "--write")
                    self.assertEqual(rc, 1)
                    self.assertEqual(payload["status"], "failed", payload)
                    self.assertIn(f"no gates-pass is recorded for {head}", payload["detail"])
                    self.assertEqual(self._lessons(root), [])

    def test_what_the_writer_answers_is_what_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = self._config(root)
            head = "a" * 40
            self._gates_pass(root, head)
            for label, answer, status, needle in (
                ("the policy writes nothing", None, "no-artifact", "writes no document"),
                (
                    "the write failed",
                    {"ok": False, "path": None, "error": "disk full", "reused": False},
                    "failed",
                    "disk full",
                ),
                (
                    "a duplicate of a durable lesson",
                    {"ok": True, "path": ".keel/learning/old.md", "error": None, "reused": True},
                    "no-artifact",
                    "duplicates .keel/learning/old.md",
                ),
            ):
                with (
                    self.subTest(label),
                    self._host(head=head, files=["src/x.py"]),
                    patch.object(cli, "_write_learning_sink", return_value=answer) as writer,
                ):
                    rc, payload, _ = self._land(config, root, "--write")
                    self.assertEqual(payload["status"], status, payload)
                    self.assertIn(needle, payload["detail"])
                    self.assertEqual(rc, 1 if status == "failed" else 0)
                    self.assertIsNone(payload["plan"]["path"])
                    # Handed the flags s11's append carries, so both render one lesson.
                    ship_args = writer.call_args.args[0]
                    self.assertEqual(
                        (ship_args.live, ship_args.append_ledger, ship_args.capture_status),
                        (True, True, "applied"),
                    )
                    self.assertEqual((ship_args.ledger_pr, ship_args.issue), (self.PR, 1203))
                    self.assertEqual(ship_args.head_sha, head)

    def test_without_an_issue_the_lesson_is_written_from_the_pull_request_alone(self):
        """`--issue` is optional, as on the ship: no issue is invented and none is asked for."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = self._config(root)
            head = "a" * 40
            self._gates_pass(root, head)
            with (
                self._host(head=head, files=["src/x.py"]),
                patch.object(cli.github, "issue_facts") as issue,
                patch.object(cli, "_write_learning_sink", return_value=None) as writer,
            ):
                rc, out, err = run(
                    ["capture-land", config, "--root", str(root), "--pr", "20", "--write", "--json"]
                )
            self.assertEqual(rc, 0, err)
            self.assertEqual(json.loads(out)["status"], "no-artifact")
            self.assertIsNone(writer.call_args.args[0].issue)
            issue.assert_not_called()

    def test_a_lesson_that_did_not_land_is_not_left_behind(self):
        """Untracked in the primary checkout, it is the orphan #1203 exists to end."""
        with _git_tmpdir() as tmp:
            _, wt = _land_repo(Path(tmp))
            reviewed = _git_stdout(wt, "rev-parse", "HEAD")
            config = self._config(wt)
            self._gates_pass(wt, reviewed)
            # `feature` was never pushed, so the fetch the landing starts with fails.
            with self._host(head=reviewed, files=["src/x.py"]):
                rc, payload, _ = self._land(config, wt, "--onto", "feature", "--write")
            self.assertEqual(rc, 1)
            self.assertEqual(payload["status"], "failed", payload)
            self.assertEqual(payload["write"]["status"], "written")
            self.assertEqual(payload["local_copy"], "removed")
            self.assertEqual(self._lessons(wt), [])

    def test_a_tracked_lesson_is_never_deleted(self):
        """After `git pull` the lesson is tracked, and every same-bytes check passes on it."""
        with _git_tmpdir() as tmp:
            _, wt = _land_repo(Path(tmp), seed_learning="# Older lesson\n")
            _run_git(wt, "push", "-q", "origin", "feature")
            config = self._config(wt)
            rc, payload, err = self._land(
                config, wt, "--artifact", ".keel/learning/old.md", "--onto", "feature"
            )
            self.assertEqual(rc, 0, err)
            self.assertEqual(payload["status"], "already-landed")
            self.assertEqual(payload["local_copy"], "kept")
            self.assertTrue((wt / ".keel" / "learning" / "old.md").is_file())
            self.assertEqual(_git_stdout(wt, "status", "--porcelain", "--", ".keel"), "")
            self.assertEqual(cli._discard_unlanded_lesson(str(wt), ".keel/learning/old.md"), "kept")
            self.assertEqual(
                cli._discard_unlanded_lesson(str(wt), ".keel/learning/gone.md"), "absent"
            )


class TestLandedLesson(unittest.TestCase):
    """`_landed_lesson` — which lesson a landing already put on a pull request (#1203)."""

    SINK = ".keel/learning"

    def _config(self):
        return cli.cfg.load_config(
            _write_config_with_ledger(
                "'true'",
                extra_policy_pack_lines=[
                    "  capture:",
                    "    enabled: true",
                    "    mode: extension",
                    "    learning:",
                    "      enabled: true",
                    "      mode: create-learning",
                    "      sink:",
                    "        kind: markdown-dir",
                ],
            )
        )

    def _marker(self, path):
        return f"chore(learning): x\n\nkeel.capture-land.v1: pr=7 issue=- path={path}\n"

    def _landing(self, sha, parent, path, *, parents=None, status="added"):
        commit = {"sha": sha, "commit": {"message": self._marker(path)}}
        facts = {
            "sha": sha,
            "parents": parents or [parent],
            "message": self._marker(path),
            "files": [path],
            "statuses": [status],
        }
        return commit, facts

    def _find(self, commits, facts, files):
        with (
            patch.object(cli, "_gh_json_list", return_value=commits),
            patch.object(
                cli, "_commit_facts", side_effect=lambda _o, sha, *, cwd: facts.get(sha)
            ) as reader,
        ):
            return cli._landed_lesson(self._config(), "o/r", 7, files, cwd="."), reader

    def test_a_lesson_below_a_later_fix_is_still_this_pull_requests(self):
        landing, facts = self._landing("L", "R", ".keel/learning/a.md")
        commits = [
            {"sha": "R", "commit": {"message": "feat: x"}},
            landing,
            {"sha": "F", "commit": {"message": "fix: after review"}},
        ]
        found, reader = self._find(commits, {"L": facts}, ["src/x.py", ".keel/learning/a.md"])
        self.assertEqual(found, {"sha": "L", "path": ".keel/learning/a.md"})
        # Commits without the marker are never read.
        reader.assert_called_once()

    def test_the_newest_carried_landing_wins(self):
        old, old_facts = self._landing("L1", "R", ".keel/learning/a.md")
        new, new_facts = self._landing("L2", "L1", ".keel/learning/b.md")
        found, _ = self._find(
            [old, new],
            {"L1": old_facts, "L2": new_facts},
            [".keel/learning/a.md", ".keel/learning/b.md"],
        )
        self.assertEqual(found["sha"], "L2")

    def test_what_is_not_a_landing_is_skipped(self):
        carried = [".keel/learning/a.md", "src/x.py"]
        good, good_facts = self._landing("G", "R", ".keel/learning/a.md")
        for label, commit, facts in (
            ("unreadable", *self._landing("U", "R", ".keel/learning/a.md")[:1], None),
            ("a merge", *self._landing("M", "R", ".keel/learning/a.md", parents=["R", "S"])),
            ("outside the sink", *self._landing("O", "R", "src/x.py")),
            (
                "a lesson the pull request no longer carries",
                *self._landing("D", "R", ".keel/learning/d.md"),
            ),
        ):
            with self.subTest(label):
                found, _ = self._find(
                    [good, {"sha": 7}, {"sha": "N", "commit": None}, commit],
                    {"G": good_facts, commit["sha"]: facts},
                    carried,
                )
                self.assertEqual(found, {"sha": "G", "path": ".keel/learning/a.md"})
                found, _ = self._find([commit], {commit["sha"]: facts}, carried)
                self.assertIsNone(found)

    def test_the_reads_are_bounded(self):
        commits = [
            {"sha": f"C{i}", "commit": {"message": self._marker(".keel/learning/a.md")}}
            for i in range(cli._COVERED_HEADS_LIMIT + 2)
        ]
        found, reader = self._find(commits, {}, [".keel/learning/a.md"])
        self.assertIsNone(found)
        self.assertEqual(reader.call_count, cli._COVERED_HEADS_LIMIT)


def _future_kind_line(pr: int, *, head_sha: str | None = None) -> str:
    """A record of a kind a later keel might append (#1400), shaped to mislead a reader.

    It carries every field a ship-run reader looks at — the pull request, a head, a
    merge, a blocking verdict, a capture marker, consent — so a reader that took it for
    a ship run would answer differently, not merely the same.
    """
    record = {
        "schema_version": ledger.LEDGER_SCHEMA_VERSION,
        "record_type": "future_kind",
        "run_id": "FUTURE-1",
        "issue": {"number": 8},
        "pull_request": {"number": pr},
        "git": {"head_sha": head_sha, "branch": "feature/issue-8"},
        "verdict": {"blocked": True},
        "gates": [{"gate": "build", "ok": False, "skipped": False, "error": "future"}],
        "assessment": {"merge": {"action": "defer", "reason": "future"}},
        "capture": {"status": "deferred", "marker": "future-marker", "artifact": "future.md"},
        "declared": {"file_count": 0, "files": []},
        "run_context": {"consent": {"status": "denied", "scopes": []}},
    }
    return json.dumps(record) + "\n"


def _with_future_kind(text: str, pr: int, *, head_sha: str | None = None) -> str:
    """``text`` with a future-kind record between its first record and the rest."""
    lines = text.splitlines(keepends=True)
    return "".join([*lines[:1], _future_kind_line(pr, head_sha=head_sha), *lines[1:]])


class TestLedgerReadersSkipUnknownKinds(unittest.TestCase):
    """Every run-ledger reader skips a record kind it does not know (#1400).

    Each test runs one reader twice over the same ledger — once as written, once with a
    ``future_kind`` line between its records — and requires the same exit code and the
    same output, plus one warning naming the skipped kind and its line. Before #1400
    the second run refused the whole ledger.
    """

    WARNING = "warning: run ledger line 2: skipped record_type 'future_kind'"

    def _mixed(self, known: str, pr: int, head_sha: str | None) -> str:
        """``known`` with the other kind's line between its two records."""
        return _with_future_kind(known, pr, head_sha=head_sha)

    def _check_stderr(self, err_known: str, err_mixed: str) -> None:
        self.assertNotIn("future_kind", err_known)
        self.assertIn(self.WARNING, err_mixed)

    def _same_result(self, known: str, invoke, *, pr: int, head_sha: str | None = None):
        self.assertEqual(len(known.splitlines()), 2, "the other line must sit between two")
        rc_known, out_known, err_known = invoke(known)
        rc_mixed, out_mixed, err_mixed = invoke(self._mixed(known, pr, head_sha))
        self.assertEqual((rc_mixed, out_mixed), (rc_known, out_known))
        self._check_stderr(err_known, err_mixed)
        return rc_known, out_known

    def _ship_applied(self, config: str, root: str, pr: int, *, artifact: str = "") -> None:
        rc, _, err = run(
            [
                "ship",
                config,
                "--root",
                root,
                "--live",
                "--append-ledger",
                "--pull-request",
                str(pr),
                "--capture-status",
                "applied",
                "--capture-artifact",
                artifact or f"artifacts/{pr}.md",
                "--approve-scope",
                "filesystem,git,github",
                "--operator",
                "tester",
            ]
        )
        self.assertEqual(rc, 0, err)

    def _shipped(self, root: str, *prs: int) -> tuple[str, Path, str]:
        """A config and a ledger holding one real `ship --append-ledger` record per PR."""
        config = _write_config_with_state_paths("'true'")
        for pr in prs:
            self._ship_applied(config, root, pr)
        path = Path(root) / "state" / "runs.jsonl"
        return config, path, path.read_text(encoding="utf-8")

    def _file_invoker(self, path: Path, argv: list[str]):
        def invoke(text: str):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            return run(argv)

        return invoke

    def test_ledger_command(self):
        with tempfile.TemporaryDirectory() as d:
            config, path, known = self._shipped(d, 160, 161)
            invoke = self._file_invoker(path, ["ledger", config, "--root", d, "--json"])
            rc, out = self._same_result(known, invoke, pr=160)
        self.assertEqual(rc, 0)
        self.assertEqual(len(json.loads(out)["records"]), 2)

    def test_status(self):
        with tempfile.TemporaryDirectory() as d:
            config, path, known = self._shipped(d, 160, 161)
            invoke = self._file_invoker(path, ["status", config, "--root", d, "--json"])
            rc, out = self._same_result(known, invoke, pr=160)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["snapshot"]["history"]["total"], 2)

    def test_capture_verify(self):
        with tempfile.TemporaryDirectory() as d:
            config, path, known = self._shipped(d, 160, 161)
            fixture = Path(d) / "merged.json"
            _write_json_fixture(fixture, [{"number": 160}, {"number": 161}])
            argv = ["capture-verify", config, "--root", d, "--merged-prs-json", str(fixture)]
            invoke = self._file_invoker(path, [*argv, "--json"])
            rc, out = self._same_result(known, invoke, pr=160)
        self.assertEqual(rc, 0, out)

    def test_capture_reconcile(self):
        with tempfile.TemporaryDirectory() as d:
            config, path, known = self._shipped(d, 160, 161)
            argv = ["capture-reconcile", config, "--root", d, "--merged-pr", "160", "--json"]
            rc, out = self._same_result(known, self._file_invoker(path, argv), pr=160)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["reconcile"]["status"], "complete")

    def test_ship_append_ledger(self):
        # s11's writer reads the ledger to refuse a second marker for the same
        # (pull request, head); the skipped record's marker is not one of them.
        with tempfile.TemporaryDirectory() as d:
            config, path, known = self._shipped(d, 160, 161)

            def invoke(text):
                path.write_text(text, encoding="utf-8")
                rc, out, err = run(
                    [
                        "ship",
                        config,
                        "--root",
                        d,
                        "--live",
                        "--json",
                        "--append-ledger",
                        "--pull-request",
                        "162",
                        "--capture-status",
                        "applied",
                        "--approve-scope",
                        "filesystem,git,github",
                        "--operator",
                        "tester",
                    ]
                )
                if rc != 0:
                    return rc, out, err
                written = path.read_text(encoding="utf-8").splitlines()
                appended = json.loads(written[-1])["pull_request"]["number"]
                run_ledger = json.loads(out)["result"]["run_ledger"]
                return rc, json.dumps([run_ledger["appended"], appended]), err

            rc, out = self._same_result(known, invoke, pr=162)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out), [True, 162])

    def test_capture_land_reads_the_artifact_from_the_ship_run(self):
        with tempfile.TemporaryDirectory() as d:
            config = _write_raw(
                "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
                "repo: tmp\ngates: [build]\nknobs:\n  build_gate_cmd: 'true'\n"
                "policy_pack:\n  name: tmp\n  reports:\n"
                "    run_ledger: 'state/runs.jsonl'\n" + "\n".join(_LAND_SINK_LINES) + "\n"
            )
            for pr in (160, 161):
                self._ship_applied(config, d, pr, artifact=f".keel/learning/{pr}.md")
            path = Path(d) / "state" / "runs.jsonl"
            known = path.read_text(encoding="utf-8")
            argv = ["capture-land", config, "--root", d, "--pr", "160", "--dry-run", "--json"]
            _, out = self._same_result(known, self._file_invoker(path, argv), pr=160)
        self.assertEqual(json.loads(out)["plan"]["path"], ".keel/learning/160.md", out)

    def _both_sources(self, command: list[str], known: str, *, pr: int):
        """Run a reader over a ``--ledger-jsonl`` fixture, then over the configured ledger.

        The four readers that take a fixture read the configured ledger without one, and
        each branch is its own call site — so each is held to the same rule.
        """
        results = {}
        for source in ("fixture", "configured"):
            with tempfile.TemporaryDirectory() as d:
                if source == "fixture":
                    path = Path(d) / "ledger.jsonl"
                    tail = ["--root", str(REPO_ROOT), "--ledger-jsonl", str(path), "--json"]
                else:
                    path = Path(d) / ledger.DEFAULT_LEDGER_PATH
                    tail = ["--root", d, "--json"]
                invoke = self._file_invoker(path, [*command, *tail])
                results[source] = self._same_result(known, invoke, pr=pr)
        return results

    def test_scope_verify(self):
        command = [
            "scope-verify",
            str(PROJECTS / "example-android.yaml"),
            "--pr",
            "300",
            "--dry-run",
            "--changed-file",
            "a.py",
        ]
        known = _scope_ledger(["a.py"]) + _scope_ledger(["b.py"], pr=301)
        for source, (rc, out) in self._both_sources(command, known, pr=300).items():
            with self.subTest(source=source):
                self.assertEqual(rc, 0)
                self.assertEqual(json.loads(out)["verification"]["status"], "pass")

    def test_consent_verify(self):
        command = [
            "consent-verify",
            str(PROJECTS / "example-android.yaml"),
            "--pr",
            "300",
            "--offline",
            "--pr-exists",
            "--merged",
        ]
        known = _consent_ledger(scopes=["git", "github"]) + _consent_ledger(scopes=["git"], pr=301)
        for source, (rc, out) in self._both_sources(command, known, pr=300).items():
            with self.subTest(source=source):
                self.assertEqual(rc, 0)
                self.assertEqual(json.loads(out)["reconcile"]["verdict"], "pass")

    def test_close_reconcile(self):
        command = [
            "close-reconcile",
            str(PROJECTS / "example-android.yaml"),
            "--offline",
            "--issue",
            "8",
            "--closed",
        ]
        known = _close_ledger(action="merge") + _close_ledger(action="merge", issue=9)
        for source, (rc, out) in self._both_sources(command, known, pr=300).items():
            with self.subTest(source=source):
                self.assertEqual(rc, 0, out)

    def test_evidence_verify(self):
        record = {
            "schema_version": ledger.LEDGER_SCHEMA_VERSION,
            "record_type": ledger.RECORD_TYPE_SHIP_RUN,
            "pull_request": {"number": 300},
        }
        other = dict(record, pull_request={"number": 301})
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for name in ("pr-comments.json", "issue-comments.json", "reviews.json"):
                (root / name).write_text("[]", encoding="utf-8")
            (root / "body.md").write_text("Closes #8", encoding="utf-8")
            command = [
                "evidence-verify",
                str(PROJECTS / "example-android.yaml"),
                "--pr",
                "300",
                "--reviewers",
                "1",
                "--pr-comments-json",
                str(root / "pr-comments.json"),
                "--issue-comments-json",
                str(root / "issue-comments.json"),
                "--pr-reviews-json",
                str(root / "reviews.json"),
                "--pr-body-file",
                str(root / "body.md"),
            ]
            known = ledger.encode_record(record) + ledger.encode_record(other)
            results = self._both_sources(command, known, pr=300)
        for source, (_, out) in results.items():
            with self.subTest(source=source):
                # Armed by the ship run the ledger holds for this PR, and by nothing else.
                self.assertEqual(json.loads(out)["gate"]["reason"], "ship-run-ledger", out)

    def test_dryrun_verify_live_after_snapshot(self):
        def fake_run(argv, **kwargs):
            if argv[:2] == ["git", "for-each-ref"]:
                return _proc("main\n")
            if argv[:3] == ["gh", "pr", "list"]:
                return _proc("[]")
            return _proc("unexpected", ok=False)

        records = [
            {
                "schema_version": ledger.LEDGER_SCHEMA_VERSION,
                "record_type": ledger.RECORD_TYPE_SHIP_RUN,
                "run_id": run_id,
            }
            for run_id in ("r1", "r2")
        ]
        with tempfile.TemporaryDirectory() as d:
            before = Path(d) / "before.json"
            before.write_text(
                json.dumps({"ledger_run_ids": ["r1", "r2"], "branches": ["main"]}),
                encoding="utf-8",
            )
            path = Path(d) / ".keel" / "state" / "run-ledger.jsonl"
            argv = [
                "dryrun-verify",
                str(PROJECTS / "example-android.yaml"),
                "--root",
                d,
                "--run-id",
                "dry-8",
                "--issue",
                "8",
                "--before-json",
                str(before),
                "--json",
            ]
            known = "".join(ledger.encode_record(r) for r in records)
            with (
                patch("keel.cli.run_argv", side_effect=fake_run),
                patch("keel.git.run_argv", side_effect=fake_run),
                patch("keel.github.run_argv", side_effect=fake_run),
            ):
                rc, out = self._same_result(known, self._file_invoker(path, argv), pr=8)
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.loads(out)["reconcile"]["verdict"], "clean")

    def test_merge_gates_sha(self):
        # The skipped record names this PR and the current head, and failed: read as a
        # ship run it would be the latest record for that head, and refuse the merge.
        records = [
            {
                "schema_version": ledger.LEDGER_SCHEMA_VERSION,
                "record_type": ledger.RECORD_TYPE_SHIP_RUN,
                "run_id": f"RUN-{pr}",
                "pull_request": {"number": pr},
                "git": {"head_sha": "head-new"},
                "verdict": {"blocked": False},
                "gates": [{"gate": "build", "ok": True, "skipped": False, "error": None}],
            }
            for pr in (123, 124)
        ]

        def invoke(text):
            def read_records(path, *, warn=None):
                return ledger.parse_records(text, warn=warn)

            with (
                patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
                patch("keel.cli.window.is_merge_open", return_value=True),
                patch(
                    "keel.cli.github.pr_merge_snapshot",
                    return_value=_json_result(
                        {
                            "headRefOid": "head-new",
                            "mergeStateStatus": "CLEAN",
                            "statusCheckRollup": [{"conclusion": "SUCCESS"}],
                        }
                    ),
                ),
                patch(
                    "keel.cli._verify_merge_evidence",
                    return_value={
                        "head_sha": "head-new",
                        "enforced": True,
                        "verification": {"status": "pass", "missing": []},
                    },
                ),
                patch("keel.cli.ledger.read_records", side_effect=read_records),
                patch(
                    "keel.cli._merge_drift_report",
                    return_value={"status": "clean", "reason": "no overtaking merge"},
                ),
                patch("keel.cli.github.merge_pr", return_value=_proc("merged")),
            ):
                return run(_merge_args(json_out=True))

        known = "".join(ledger.encode_record(r) for r in records)
        rc, out = self._same_result(known, invoke, pr=123, head_sha="head-new")
        self.assertEqual(rc, 0, out)
        self.assertTrue(json.loads(out)["gates_sha"]["matched"])


def _misleading_delegation_line(pr: int, *, head_sha: str | None = None) -> str:
    """A consent_delegation record naming ``pr`` and ``head_sha``, carrying every field a
    ship-run reader looks at with the answer that would change its result (#1400)."""
    return _delegation_line(
        pr=pr,
        head_sha=head_sha,
        run_id="DELEGATION-1",
        issue={"number": 8},
        git={"head_sha": head_sha, "branch": "feature/issue-8"},
        verdict={"blocked": True},
        gates=[{"gate": "build", "ok": False, "skipped": False, "error": "delegation"}],
        assessment={"merge": {"action": "defer", "reason": "delegation"}},
        capture={"status": "deferred", "marker": "delegation-marker", "artifact": "d.md"},
        declared={"file_count": 0, "files": []},
        run_context={"consent": {"status": "denied", "scopes": []}},
    )


class TestLedgerReadersIgnoreConsentDelegations(TestLedgerReadersSkipUnknownKinds):
    """Every run-ledger reader answers the same with a consent_delegation line between
    two ship runs (#1400) — a kind this keel knows, so nothing is skipped or warned about,
    and only consent-verify and ``keel ledger`` read it."""

    def _mixed(self, known: str, pr: int, head_sha: str | None) -> str:
        lines = known.splitlines(keepends=True)
        delegation = _misleading_delegation_line(pr, head_sha=head_sha)
        return "".join([*lines[:1], delegation, *lines[1:]])

    def _check_stderr(self, err_known: str, err_mixed: str) -> None:
        self.assertNotIn("skipped record_type", err_mixed)
        self.assertEqual(err_mixed, err_known)

    def test_ledger_command(self):
        # `keel ledger` lists the ledger as written: the delegation is a record, counted
        # by type, and the capture health is the ship runs' alone.
        with tempfile.TemporaryDirectory() as d:
            config, path, known = self._shipped(d, 160, 161)
            argv = ["ledger", config, "--root", d, "--json"]
            invoke = self._file_invoker(path, argv)
            rc_known, out_known, _ = invoke(known)
            rc, out, err = invoke(self._mixed(known, 160, None))
            text_rc, text, _ = run(argv[:-1])
        self.assertEqual((rc, rc_known, text_rc), (0, 0, 0), err)
        mixed, plain = json.loads(out), json.loads(out_known)
        self.assertEqual(
            [r["record_type"] for r in mixed["records"]],
            ["ship_run", "consent_delegation", "ship_run"],
        )
        self.assertEqual(mixed["record_count"], 3)
        self.assertEqual(
            mixed["record_types"], {"ship_run": 2, "consent_delegation": 1, "jury_followup": 0}
        )
        self.assertEqual(
            plain["record_types"], {"ship_run": 2, "consent_delegation": 0, "jury_followup": 0}
        )
        self.assertEqual(mixed["capture_health"], plain["capture_health"])
        self.assertIn("by type       : ship_run 2, consent_delegation 1", text)


class ShipReusesTheHeadsPostedPanel(unittest.TestCase):
    """#1437: `keel ship`'s jury gate reuses the panel already posted for the head.

    On a jury-panel tier s7 runs the panel once and `keel review --from-jury` posts it; the
    jury gate used to convene a second paid panel at `ship --append-ledger`, whose result
    nothing tied to the posted one.
    """

    HEAD = "abc123"

    def _config(self, root: str) -> str:
        path = Path(root) / "project.yaml"
        path.write_text(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\nowner: acme\n"
            "repo: widget\ngates: [build, jury]\nknobs:\n  build_gate_cmd: 'true'\n"
            "policy_pack:\n  name: tmp\n  reports:\n    run_ledger: 'state/runs.jsonl'\n",
            encoding="utf-8",
        )
        return str(path)

    @staticmethod
    def _jury_comment(verdict, *, head="abc123", findings=(), association="OWNER", **extra):
        return {
            "id": 4242,
            "html_url": "https://github.com/acme/widget/pull/7#issuecomment-4242",
            "body": artifacts.render_jury_verdict(
                head_sha=head,
                participants=("alpha (anthropic)", "beta (google)"),
                verdict=verdict,
                findings_summary=list(findings),
            ),
            "author_association": association,
            **extra,
        }

    def _ship(
        self, comments, *, pr="7", ledger_pr=None, head="abc123", comments_error=None, panel=None
    ):
        """Run `keel ship --live --append-ledger`; return (rc, jury gate entry, run_gate spy)."""

        def gh_list(args, *, cwd):
            if comments_error is not None:
                raise comments_error
            return comments

        convened = panel or (True, [], False)
        with (
            tempfile.TemporaryDirectory() as root,
            patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
            patch("keel.cli.github.ci_conclusion", return_value=None),
            patch("keel.cli.github.ci_check_names", return_value=None),
            patch("keel.cli.github.ci_workflow_names", return_value=None),
            patch("keel.cli._gh_json_list", side_effect=gh_list),
            patch(
                "keel.cli._gh_json",
                return_value={"head": {"sha": head, "repo": {"full_name": "acme/widget"}}},
            ),
            patch("keel.cli._covered_heads", return_value=()),
            patch("keel.cli.git.rev_parse", return_value=head),
            patch("keel.cli.git.diff", return_value="diff --git a/src/x.py b/src/x.py\n"),
            patch("keel.jury.run_gate", return_value=convened) as run_gate,
        ):
            argv = [
                "ship",
                self._config(root),
                "--root",
                root,
                "--live",
                "--json",
                "--append-ledger",
                "--run-id",
                "RUN-1437",
                "--issue",
                "1437",
                "--capture-status",
                "deferred",
                "--approve-scope",
                "filesystem,git,github",
                "--operator",
                "tester",
            ]
            if pr is not None:
                argv += ["--pr", pr]
            if ledger_pr is not None:
                argv += ["--pull-request", ledger_pr]
            if head is not None:
                argv += ["--head-sha", head]
            rc, out, err = run(argv)
        data = json.loads(out)
        record = data["result"]["run_ledger"]["record"]
        entry = next(gate for gate in record["gates"] if gate["gate"] == "jury")
        return rc, entry, run_gate, data

    def test_an_approving_posted_panel_is_reused_and_no_panel_is_convened(self):
        rc, entry, run_gate, data = self._ship([self._jury_comment("LGTM")])

        run_gate.assert_not_called()
        self.assertTrue(entry["ok"])
        self.assertEqual(entry["source"], "reused")
        self.assertEqual(
            entry["reused_from"],
            {
                "head_sha": "abc123",
                "comment_id": 4242,
                "url": "https://github.com/acme/widget/pull/7#issuecomment-4242",
            },
        )
        self.assertTrue(ledger.record_gates_passed(data["result"]["run_ledger"]["record"]))

    def test_a_rejecting_or_abstaining_posted_panel_fails_the_reused_gate(self):
        for verdict in ("REQUEST_CHANGES", "ABSTAIN"):
            with self.subTest(verdict=verdict):
                _rc, entry, run_gate, data = self._ship([self._jury_comment(verdict)])
                run_gate.assert_not_called()
                self.assertEqual((entry["ok"], entry["source"]), (False, "reused"))
                self.assertFalse(ledger.record_gates_passed(data["result"]["run_ledger"]["record"]))

    def test_a_posted_major_finding_fails_an_approving_reused_panel(self):
        _rc, entry, run_gate, data = self._ship(
            [self._jury_comment("LGTM", findings=["major: drops the error"])]
        )

        run_gate.assert_not_called()
        self.assertEqual((entry["ok"], entry["source"]), (False, "reused"))
        self.assertFalse(ledger.record_gates_passed(data["result"]["run_ledger"]["record"]))

    def test_a_panel_posted_for_another_head_is_not_reused(self):
        _rc, entry, run_gate, _data = self._ship([self._jury_comment("LGTM", head="old999")])

        run_gate.assert_called_once()
        self.assertEqual(entry["source"], "ran")
        self.assertNotIn("reused_from", entry)

    def test_an_untrusted_posted_panel_is_not_reused(self):
        _rc, entry, run_gate, _data = self._ship([self._jury_comment("LGTM", association="NONE")])

        run_gate.assert_called_once()
        self.assertEqual(entry["source"], "ran")

    def test_without_a_pull_request_head_or_readable_comments_the_panel_runs(self):
        cases = {
            "no pull request": {"pr": None},
            "no head": {"pr": None, "ledger_pr": "7", "head": None},
            "comments unreadable": {"comments_error": ValueError("gh api failed")},
        }
        for name, kwargs in cases.items():
            with self.subTest(name):
                # The convened panel rejects: a read failure must never become a pass.
                _rc, entry, run_gate, _data = self._ship(
                    [self._jury_comment("LGTM")],
                    panel=(False, [fnd.Finding("major", "convened", "jury")], False),
                    **kwargs,
                )
                run_gate.assert_called_once()
                self.assertEqual((entry["ok"], entry["source"]), (False, "ran"))

    def test_a_posted_comment_keel_did_not_render_is_not_reused(self):
        bare = {
            "body": "keel.jury-verdict.v1\nhead: abc123\n\nAI Jury verdict: LGTM.\n",
            "author_association": "OWNER",
        }
        _rc, entry, run_gate, _data = self._ship([bare])

        run_gate.assert_called_once()
        self.assertEqual(entry["source"], "ran")

    def test_a_plan_without_the_jury_gate_reads_no_comments(self):
        args = Namespace(pr=7, ledger_pr=None, head_sha="abc123", root=".")
        spec = gates.GateSpec("build", "command", "test", "block")
        transport = github_transport.resolve(_merge_capability_report())
        with patch("keel.cli._gh_json_list") as fetch:
            self.assertIsNone(cli._posted_panel(args, None, [spec], transport, gating=True))
        fetch.assert_not_called()


class TestMergeStateReason(unittest.TestCase):
    """#1506: a non-mergeable merge state names what to do, not GitHub's raw word."""

    @staticmethod
    def _ci(pending=(), failing=()):
        return {
            "state": "pending",
            "pending_checks": list(pending),
            "failing_checks": list(failing),
        }

    def reason(self, state, ci=None):
        return cli._merge_state_reason(state, ci, "main", 7)

    def test_behind(self):
        self.assertEqual(
            self.reason("BEHIND"),
            ("behind", "branch is behind main; update it: gh pr update-branch 7"),
        )

    def test_dirty(self):
        code, text = self.reason("DIRTY")
        self.assertEqual(code, "conflicts")
        self.assertIn("merge conflicts with main", text)

    def test_draft(self):
        self.assertEqual(
            self.reason("DRAFT"),
            ("draft", "PR is a draft; mark it ready for review: gh pr ready 7"),
        )

    def test_unstable_with_pending_checks_says_pending(self):
        code, text = self.reason("UNSTABLE", self._ci(pending=["lint", "test"]))
        self.assertEqual(code, "checks-pending")
        self.assertEqual(text, "2 checks still pending: lint, test")
        self.assertNotIn("UNSTABLE", text)

    def test_unstable_with_failing_checks_names_them(self):
        code, text = self.reason("UNSTABLE", self._ci(pending=["a"], failing=["lint"]))
        self.assertEqual(code, "checks-failing")
        self.assertEqual(text, "1 check failing: lint")

    def test_unstable_names_are_capped(self):
        code, text = self.reason("UNSTABLE", self._ci(pending=[f"c{i}" for i in range(8)]))
        self.assertEqual(text, "8 checks still pending: c0, c1, c2, c3, c4, and 3 more")

    def test_unstable_without_ci_detail_falls_back(self):
        for ci in (None, {"state": "pass"}):
            self.assertEqual(
                self.reason("UNSTABLE", ci), ("unstable", "PR merge state is UNSTABLE")
            )

    def test_blocked_names_protection_and_known_checks(self):
        code, text = self.reason("BLOCKED")
        self.assertEqual(code, "blocked")
        self.assertIn("branch protection", text)
        self.assertNotIn("pending", text)
        _, text = self.reason("BLOCKED", self._ci(pending=["test"]))
        self.assertIn("; 1 check still pending: test", text)
        code, text = self.reason("BLOCKED", self._ci(pending=["a"], failing=["lint", "fmt"]))
        self.assertEqual(code, "blocked")
        self.assertTrue(text.endswith("; 2 checks failing: lint, fmt"))
        self.assertNotIn("pending", text)

    def test_unknown_state_keeps_raw_text(self):
        self.assertEqual(self.reason("WEIRD"), ("merge-state", "PR merge state is WEIRD"))

    def test_rollup_collects_check_names(self):
        rollup = [
            {"name": "lint", "conclusion": "FAILURE"},
            {"name": "test", "status": "IN_PROGRESS"},
            {"context": "ci/x", "state": "PENDING"},
            {"name": "ok", "conclusion": "SUCCESS"},
            {"conclusion": "FAILURE"},
        ]
        ci = cli._ci_rollup_state(rollup)
        self.assertEqual(ci["state"], "fail")
        self.assertEqual(ci["failing_checks"], ["lint", "(unnamed check)"])
        self.assertEqual(ci["pending_checks"], ["test", "ci/x"])
        self.assertEqual(cli._ci_rollup_state(rollup[1:3])["pending_checks"], ["test", "ci/x"])
        for case in ([], [{"name": "ok", "conclusion": "SUCCESS"}], rollup[1:3], rollup[:1]):
            state = cli._ci_rollup_state(case)
            self.assertIsInstance(state["pending_checks"], list)
            self.assertIsInstance(state["failing_checks"], list)
        self.assertEqual(cli._ci_rollup_state([])["failing_checks"], [])

    def test_merge_command_reports_pending_instead_of_unstable(self):
        with (
            patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
            patch("keel.cli.window.is_merge_open", return_value=True),
            patch(
                "keel.cli.github.pr_merge_snapshot",
                return_value=_json_result(
                    {
                        "mergeStateStatus": "UNSTABLE",
                        "statusCheckRollup": [{"name": "test", "status": "IN_PROGRESS"}],
                    }
                ),
            ),
        ):
            rc, out, _ = run(_merge_args(json_out=True))
        payload = json.loads(out)
        self.assertEqual(rc, 1)
        self.assertEqual(payload["reason"], "1 check still pending: test")
        self.assertEqual(payload["reason_code"], "checks-pending")
        self.assertEqual(payload["ci"]["pending_checks"], ["test"])
        self.assertEqual(payload["ci"]["failing_checks"], [])


class TestPullRequestBase(unittest.TestCase):
    """A stacked pull request is diffed against its own base, not ``base_branch`` (#1585).

    Modelled on a pull request whose base is ``ios/auto-sync`` while the project
    base is ``develop``. The stack adds files that match a tier-3 glob and a
    declared workflow; the pull request itself changes 33 files that match neither.
    Diffing ``develop`` sees both sets (tier 3, the workflow missing). Diffing the
    pull request's base sees 33 files (tier 2, the workflow not expected).
    """

    PR_COUNT = 33
    STACK_COUNT = 8

    def _git(self, root: str, *args: str) -> None:
        subprocess.run(["git", "-C", root, *args], check=True, capture_output=True, text=True)

    def _repo(self) -> tuple[str, str]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = tmp.name
        self._git(root, "init", "-b", "develop")
        self._git(root, "config", "user.email", "test@example.com")
        self._git(root, "config", "user.name", "Test User")
        self._git(root, "config", "commit.gpgsign", "false")
        readme = Path(root) / "README.md"
        readme.write_text("base\n", encoding="utf-8")
        self._git(root, "add", "README.md")
        self._git(root, "commit", "-m", "develop")
        self._git(root, "checkout", "-b", "ios/auto-sync")
        web = Path(root) / "web"
        web.mkdir()
        for i in range(self.STACK_COUNT):
            (web / f"w{i}.py").write_text("stack\n", encoding="utf-8")
        self._git(root, "add", "web")
        self._git(root, "commit", "-m", "stack")
        self._git(root, "checkout", "-b", "feature/stacked")
        ios = Path(root) / "ios"
        ios.mkdir()
        for i in range(self.PR_COUNT):
            (ios / f"f{i}.swift").write_text("change\n", encoding="utf-8")
        self._git(root, "add", "ios")
        self._git(root, "commit", "-m", "pr")
        config = Path(root) / "project.yaml"
        config.write_text(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: develop\n"
            "owner: acme\nrepo: tmp\ngates: [build]\nknobs:\n  build_gate_cmd: 'true'\n"
            "  tier3_globs: ['web/**']\n  ci_workflows:\n"
            "    'Web CI': 'web/**'\n",
            encoding="utf-8",
        )
        develop = git.changed_files("refs/heads/develop", "HEAD", cwd=root) or []
        stacked = git.changed_files("refs/heads/ios/auto-sync", "HEAD", cwd=root) or []
        self.assertEqual(len(stacked), self.PR_COUNT)
        self.assertEqual(len(develop), self.PR_COUNT + self.STACK_COUNT)
        return root, str(config)

    def test_the_helper_keeps_the_config_object_until_the_base_actually_changes(self):
        root, path = self._repo()
        config = cli.cfg.load_config(path)
        self.assertIs(cli._effective_base_config(config, None, root), config)
        with patch("keel.github.pr_base_ref_name", return_value=None) as looked:
            self.assertIs(cli._effective_base_config(config, 6054, root), config)
        looked.assert_called_once_with(6054, repo="acme/tmp", cwd=root)
        no_owner = dataclasses.replace(config, owner="")
        with patch("keel.github.pr_base_ref_name", return_value=None) as looked:
            cli._effective_base_config(no_owner, 6054, root)
        looked.assert_called_once_with(6054, repo=None, cwd=root)
        for same in ("", "develop", "  develop  "):
            with patch("keel.github.pr_base_ref_name", return_value=same):
                self.assertIs(cli._effective_base_config(config, 6054, root), config)
        with patch("keel.github.pr_base_ref_name", return_value="ios/auto-sync"):
            replaced = cli._effective_base_config(config, 6054, root)
        self.assertEqual(replaced.base_branch, "ios/auto-sync")
        self.assertEqual(config.base_branch, "develop")

    def test_capture_land_and_evidence_verify_resolve_the_pull_request_base(self):
        # The lesson sink expands ``{base_branch}``: the writer (ship), the lander and
        # the readers (merge, evidence-verify) must expand it against one base (#1585).
        root, path = self._repo()
        for argv in (
            ["capture-land", path, "--root", root, "--pr", "6054"],
            ["evidence-verify", path, "--root", root, "--pr", "6054"],
        ):
            with patch("keel.cli._effective_base_config", side_effect=RuntimeError("seen")) as h:
                with self.assertRaises(RuntimeError):
                    run(argv)
            self.assertEqual(h.call_args.args[1:], (6054, root), argv[0])

    def test_ship_review_and_run_gates_use_the_pull_request_base(self):
        root, path = self._repo()
        reviews = Path(root) / "reviews.json"
        reviews.write_text(
            json.dumps(
                [
                    {"reviewer": "A", "verdict": "LGTM"},
                    {"reviewer": "B", "verdict": "LGTM"},
                    {"reviewer": "C", "verdict": "LGTM"},
                ]
            ),
            encoding="utf-8",
        )
        # No pull request: the configured base, and the whole stack.
        rc, out, _ = run(["ship", path, "--root", root])
        self.assertEqual(rc, 0)
        self.assertIn("(base develop)", out)
        self.assertIn(f"changed files : {self.PR_COUNT + self.STACK_COUNT}", out)
        self.assertIn("TIER-3", out)
        self.assertNotIn("declared, never ran", out)

        ci = (
            patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
            patch("keel.github.pr_head_ref_oid", return_value=git.rev_parse("HEAD", cwd=root)),
            patch("keel.github.ci_conclusion", return_value="SUCCESS"),
            patch("keel.github.ci_check_names", return_value=["iOS CI"]),
            patch("keel.github.ci_workflow_names", return_value=["iOS CI"]),
        )
        ship_pr = ["ship", path, "--root", root, "--pr", "6054"]
        with ci[0], ci[1], ci[2], ci[3], ci[4]:
            # Lookup failed: same answer as no pull request, and the declared
            # workflow is missing because the stack's files match its glob.
            rc, out, err = run(ship_pr)
            self.assertEqual(rc, 1, err)
            self.assertIn("(base develop)", out)
            self.assertIn(f"changed files : {self.PR_COUNT + self.STACK_COUNT}", out)
            self.assertIn("TIER-3", out)
            self.assertIn("Web CI", out)
            self.assertIn("declared, never ran", out)

            with patch("keel.github.pr_base_ref_name", return_value="ios/auto-sync"):
                rc, out, err = run(ship_pr)
                self.assertEqual(rc, 0, err + out)
                self.assertIn("(base ios/auto-sync)", out)
                self.assertIn(f"changed files : {self.PR_COUNT}", out)
                self.assertNotIn(f"changed files : {self.PR_COUNT + self.STACK_COUNT}", out)
                self.assertIn("TIER-2", out)
                self.assertNotIn("TIER-3", out)
                self.assertNotIn("declared, never ran", out)

                review = [
                    "review",
                    path,
                    "--root",
                    root,
                    "--pr",
                    "6054",
                    "--reviews",
                    str(reviews),
                    "--head-sha",
                    "abc",
                    "--dry-run",
                ]
                rc, out, err = run(review)
                self.assertEqual(rc, 0, err)
                self.assertIn("(base ios/auto-sync)", out)

        # The module stub answers the lookup with nothing, so review falls back
        # to ``develop``.
        with patch("keel.cli.runtime.detect", return_value=_merge_capability_report()):
            rc, out, err = run(review)
        self.assertEqual(rc, 0, err)
        self.assertIn("(base develop)", out)

        seen: list[str] = []
        real_diff = git.diff

        def spy(base, head, cwd=None, _run=None):
            seen.append(base)
            return real_diff(base, head, cwd=cwd, _run=_run)

        with patch("keel.git.diff", side_effect=spy):
            rc, _, err = run(["run-gates", path, "--root", root])
            self.assertEqual(rc, 0, err)
            self.assertTrue(seen)
            self.assertTrue(all("develop" in base and "ios/auto-sync" not in base for base in seen))
            seen.clear()
            with patch("keel.github.pr_base_ref_name", return_value="ios/auto-sync"):
                rc, _, err = run(["run-gates", path, "--root", root, "--pull-request", "6054"])
            self.assertEqual(rc, 0, err)
            self.assertTrue(seen)
            self.assertTrue(all("ios/auto-sync" in base for base in seen))

    def test_merge_and_finish_name_the_pull_request_base(self):
        root, path = self._repo()
        with (
            patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
            patch("keel.github.pr_base_ref_name", return_value="ios/auto-sync"),
            patch(
                "keel.cli.github.pr_merge_snapshot",
                return_value=_json_result(
                    {
                        "mergeStateStatus": "DIRTY",
                        "statusCheckRollup": [{"conclusion": "SUCCESS"}],
                    }
                ),
            ),
        ):
            rc, out, err = run(
                [
                    "merge",
                    path,
                    "--root",
                    root,
                    "--pr",
                    "6054",
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "t",
                    "--json",
                ]
            )
        self.assertEqual(rc, 1, err)
        reason = json.loads(out)["reason"]
        self.assertIn("ios/auto-sync", reason)
        self.assertNotIn("develop", reason)

        bases: list[str] = []
        real_summary = cli._finish_ci_summary

        def spy(ci, base, pr):
            bases.append(base)
            return real_summary(ci, base, pr)

        def snapshot(_args):
            return (
                "gh",
                {
                    "ci": {"state": "pass", "failing_checks": [], "pending_checks": []},
                    "head_sha": "abc",
                    "branch": "feature/stacked",
                },
            )

        with (
            patch("keel.github.pr_base_ref_name", return_value="ios/auto-sync"),
            patch("keel.cli._finish_ci_summary", side_effect=spy),
            patch("keel.cli._merge_snapshot_over_best_transport", side_effect=snapshot),
            patch("keel.cli._finish_invoke", return_value={"exit_code": 0, "stderr": ""}),
        ):
            run(["finish", path, "--root", root, "--pr", "6054", "--issue", "1"])
        self.assertEqual(bases, ["ios/auto-sync"])


class TestPullRequestHead(unittest.TestCase):
    """`keel ship` diffs the PR head rather than the local checkout (#1589)."""

    PR_COUNT = 8

    def _git(self, root: str, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", root, *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def _repo(self) -> tuple[str, str, str, str, list[str]]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = tmp.name
        self._git(root, "init", "-b", "main")
        self._git(root, "config", "user.email", "test@example.com")
        self._git(root, "config", "user.name", "Test User")
        self._git(root, "config", "commit.gpgsign", "false")
        (Path(root) / "README.md").write_text("base\n", encoding="utf-8")
        self._git(root, "add", "README.md")
        self._git(root, "commit", "-m", "main")
        main_sha = self._git(root, "rev-parse", "HEAD")

        self._git(root, "checkout", "-b", "feat/pr-head")
        core = Path(root) / "core"
        core.mkdir()
        expected = []
        for i in range(self.PR_COUNT):
            rel = f"core/f{i}.py"
            (Path(root) / rel).write_text(f"x = {i}\n", encoding="utf-8")
            expected.append(rel)
        self._git(root, "add", "core")
        self._git(root, "commit", "-m", "pr head changes")
        pr_head = self._git(root, "rev-parse", "HEAD")

        # Return the checkout to main (empty diff against main) and dirty the working tree.
        self._git(root, "checkout", "main")
        (Path(root) / "README.md").write_text("dirty working tree\n", encoding="utf-8")
        config = Path(root) / "project.yaml"
        config.write_text(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
            "owner: acme\nrepo: tmp\ngates: [build]\nknobs:\n  build_gate_cmd: 'true'\n"
            "  tier3_globs: ['core/**']\n  ci_workflows:\n"
            "    'Core CI': 'core/**'\n",
            encoding="utf-8",
        )
        return root, str(config), main_sha, pr_head, expected

    @staticmethod
    def _shell_command(argv: list[str]) -> str:
        """Quote ``argv`` for ``run_command``'s ``shell=True``.

        On Windows the shell is cmd.exe, and CPython wraps the string as
        ``cmd.exe /c "{command}"``. ``shlex.quote`` emits single quotes, which
        cmd.exe treats as ordinary characters, so the executable name is
        illegal ("The filename, directory name, or volume label syntax is
        incorrect."). ``list2cmdline`` is the quoting cmd.exe accepts.
        ``shlex.join`` stays correct for a POSIX shell.
        """
        if os.name == "nt":
            return subprocess.list2cmdline(argv)
        return shlex.join(argv)

    def _probe_command(self) -> tuple[str, Path]:
        probe_dir = tempfile.TemporaryDirectory()
        self.addCleanup(probe_dir.cleanup)
        probe_out = Path(probe_dir.name) / "probe.json"
        probe_script = Path(probe_dir.name) / "probe.py"
        probe_script.write_text(
            "import json, os, pathlib, subprocess\n"
            "head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()\n"
            "has_core = pathlib.Path('core/f0.py').is_file()\n"
            "readme = pathlib.Path('README.md').read_text(encoding='utf-8')\n"
            f"pathlib.Path({str(probe_out)!r}).write_text(\n"
            "    json.dumps({'cwd': os.getcwd(), 'head': head, 'has_core': has_core, "
            "'readme': readme, 'git_dir': os.environ.get('GIT_DIR'), "
            "'git_work_tree': os.environ.get('GIT_WORK_TREE'), "
            "'keep': os.environ.get('KEEL_TEST_KEEP')}),\n"
            "    encoding='utf-8',\n"
            ")\n"
            "raise SystemExit(0 if has_core else 1)\n",
            encoding="utf-8",
        )
        # The script stays outside the checkout. The worktree cases run the gate
        # in a detached checkout of the already-recorded PR head, which would
        # not contain a file added to the operator's tree afterwards.
        command = self._shell_command([sys.executable, str(probe_script)])
        loaded = yaml_helper.load(f"build_gate_cmd: {json.dumps(command)}\n")
        self.assertEqual(loaded["build_gate_cmd"], command)
        return command, probe_out

    def test_shell_command_quotes_for_cmd_exe_and_survives_yaml(self):
        """A Windows path must reach cmd.exe unchanged after project.yaml is loaded.

        ``\\x64`` and ``\\Users`` are real prefixes. A YAML escape that ate
        ``\\x`` or ``\\U`` would hand the gate a different command than the
        helper built, and a leading single quote is the filename cmd.exe rejects.
        """
        argv = [
            r"C:\hostedtoolcache\windows\Python\3.12.8\x64\python.exe",
            r"C:\Users\runneradmin\AppData\Local\Temp\run_tests.py",
        ]
        with patch.object(os, "name", "nt"):
            command = self._shell_command(argv)
        self.assertEqual(command, subprocess.list2cmdline(argv))
        self.assertFalse(command.startswith("'"))
        loaded = yaml_helper.load(f"build_gate_cmd: {json.dumps(command)}\n")
        self.assertEqual(loaded["build_gate_cmd"], command)
        with patch.object(os, "name", "posix"):
            self.assertEqual(self._shell_command(argv), shlex.join(argv))

    def test_ship_with_pr_uses_head_ref_oid_when_head_sha_omitted(self):
        root, path, _main_sha, pr_head, expected = self._repo()
        with (
            patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
            patch("keel.github.pr_head_ref_oid", return_value=pr_head) as looked,
            patch("keel.github.ci_conclusion", return_value="SUCCESS"),
            patch("keel.github.ci_check_names", return_value=["Core CI"]),
            patch("keel.github.ci_workflow_names", return_value=["Core CI"]),
        ):
            rc, out, err = run(["ship", path, "--root", root, "--pr", "1589", "--json"])
        self.assertEqual(rc, 0, err + out)
        looked.assert_called_once_with(1589, repo="acme/tmp", cwd=root)
        res = json.loads(out)["result"]
        self.assertEqual(res["changed_file_count"], self.PR_COUNT)
        self.assertEqual(res["changed_files"], expected)
        self.assertNotIn("README.md", res["changed_files"])
        self.assertEqual(res["assessment"]["tier"], 3)

    def test_ship_with_pr_over_non_gh_transport_refuses_without_head_sha(self):
        root, path, _main_sha, pr_head, _expected = self._repo()
        config = cli.cfg.load_config(path)
        args = cli.argparse.Namespace(pr=1589, head_sha=None, root=root)
        mcp = cli.argparse.Namespace(name="mcp")
        expected_err = "could not read the PR head for #1589; pass --head-sha"
        with patch("keel.github.pr_head_ref_oid") as looked:
            self.assertEqual(cli._ship_target_head(args, config, mcp), (None, expected_err))
            _, _, refusal = cli._resolve_ship_diff_refs(args, config, mcp)
            self.assertEqual(refusal, expected_err)
        looked.assert_not_called()

        # No PR targeted: None means local HEAD with no refusal.
        no_pr = cli.argparse.Namespace(pr=None, head_sha=None, root=root)
        self.assertEqual(cli._ship_target_head(no_pr, config, mcp), (None, None))

        # Without owner/repo, pr_head_ref_oid is called with repo=None.
        no_owner = dataclasses.replace(config, owner="")
        gh = cli.argparse.Namespace(name="gh")
        with patch("keel.github.pr_head_ref_oid", return_value=pr_head) as looked:
            self.assertEqual(cli._ship_target_head(args, no_owner, gh), (pr_head, None))
        looked.assert_called_once_with(1589, repo=None, cwd=root)

    def test_ship_refuses_when_pr_head_ref_oid_fails_or_is_blank(self):
        root, path, _main_sha, _pr_head, _expected = self._repo()
        expected_err = "could not read the PR head for #1589; pass --head-sha"
        for oid in (None, "", "   "):
            with (
                self.subTest(oid=oid),
                patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
                patch("keel.github.pr_head_ref_oid", return_value=oid),
            ):
                rc_json, out_json, _ = run(["ship", path, "--root", root, "--pr", "1589", "--json"])
                rc_text, out_text, err_text = run(["ship", path, "--root", root, "--pr", "1589"])
            self.assertEqual(rc_json, 1)
            payload = json.loads(out_json)
            self.assertEqual(payload["error"], expected_err)
            self.assertNotIn("result", payload)
            self.assertEqual(rc_text, 1)
            self.assertEqual(out_text, "")
            self.assertIn(expected_err, err_text)

    def test_resolve_ship_diff_refs_refuses_when_target_and_local_head_are_unreadable(self):
        with tempfile.TemporaryDirectory() as empty_dir:
            config_path = Path(empty_dir) / "project.yaml"
            config_path.write_text(
                "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
                "owner: acme\nrepo: tmp\ngates: [build]\nknobs:\n  build_gate_cmd: 'true'\n",
                encoding="utf-8",
            )
            config = cli.cfg.load_config(str(config_path))
            missing = "e" * 40
            args = cli.argparse.Namespace(pr=1589, ledger_pr=None, head_sha=missing, root=empty_dir)
            gh = cli.argparse.Namespace(name="gh")
            _base, head, refusal = cli._resolve_ship_diff_refs(args, config, gh)
            self.assertEqual(head, missing)
            self.assertIsNotNone(refusal)
            self.assertIn(missing, refusal)
            self.assertIn("checkout HEAD is unreadable", refusal)

            with patch("keel.cli.runtime.detect", return_value=_merge_capability_report()):
                rc, out, _ = run(
                    [
                        "ship",
                        str(config_path),
                        "--root",
                        empty_dir,
                        "--pr",
                        "1589",
                        "--head-sha",
                        missing,
                        "--json",
                    ]
                )
            self.assertEqual(rc, 1)
            payload = json.loads(out)
            self.assertEqual(payload["error"], refusal)
            self.assertNotIn("result", payload)

    def test_ship_pins_resolved_head_ref_oid_in_ledger_and_posted_panel(self):
        root, _path, _main_sha, pr_head, _expected = self._repo()
        build_cmd, probe_out = self._probe_command()
        config_path = Path(root) / "project.yaml"
        config_path.write_text(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
            f"owner: acme\nrepo: tmp\ngates: [build, jury]\nknobs:\n"
            f"  build_gate_cmd: {json.dumps(build_cmd)}\n"
            "  tier3_globs: ['core/**']\n"
            "policy_pack:\n  name: tmp\n  reports:\n    run_ledger: 'state/runs.jsonl'\n",
            encoding="utf-8",
        )
        jury_comment = {
            "id": 9101,
            "html_url": "https://github.com/acme/tmp/pull/1589#issuecomment-9101",
            "body": artifacts.render_jury_verdict(
                head_sha=pr_head,
                participants=("alpha (anthropic)", "beta (google)"),
                verdict="LGTM",
                findings_summary=[],
            ),
            "author_association": "OWNER",
        }
        with (
            patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
            patch("keel.github.pr_head_ref_oid", return_value=pr_head),
            patch("keel.github.ci_conclusion", return_value="SUCCESS"),
            patch("keel.github.ci_check_names", return_value=["CI"]),
            patch("keel.github.ci_workflow_names", return_value=["CI"]),
            patch("keel.cli._gh_json_list", return_value=[jury_comment]),
            patch(
                "keel.cli._gh_json",
                return_value={"head": {"sha": pr_head, "repo": {"full_name": "acme/tmp"}}},
            ),
            patch("keel.cli._covered_heads", return_value=()),
            patch("keel.jury.run_gate") as run_gate,
        ):
            rc, out, err = run(
                [
                    "ship",
                    str(config_path),
                    "--root",
                    root,
                    "--pr",
                    "1589",
                    "--live",
                    "--json",
                    "--append-ledger",
                    "--run-id",
                    "RUN-1589",
                    "--capture-status",
                    "not-run",
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                ]
            )
        self.assertEqual(rc, 0, err + out)
        run_gate.assert_not_called()
        probe = json.loads(probe_out.read_text(encoding="utf-8"))
        self.assertNotEqual(Path(probe["cwd"]).resolve(), Path(root).resolve())
        self.assertEqual(probe["head"], pr_head)
        self.assertTrue(probe["has_core"])
        self.assertEqual(probe["readme"], "base\n")
        self.assertFalse(Path(probe["cwd"]).exists())

        data = json.loads(out)
        record = data["result"]["run_ledger"]["record"]
        self.assertEqual(record["git"]["head_sha"], pr_head)
        jury_entry = next(g for g in record["gates"] if g["gate"] == "jury")
        self.assertEqual((jury_entry["ok"], jury_entry["source"]), (True, "reused"))
        self.assertEqual(jury_entry["reused_from"]["head_sha"], pr_head)

        records = ledger.read_records(Path(root) / "state/runs.jsonl")
        matched, matched_rec = ledger.gates_pass_for_head(records, 1589, pr_head)
        self.assertTrue(matched)
        self.assertEqual(matched_rec["git"]["head_sha"], pr_head)

    def test_ship_from_main_runs_gates_in_pr_head_worktree_and_cleans_up(self):
        root, _path, _main_sha, pr_head, _expected = self._repo()
        # Keep the PR commit only in the object database (no branch ref).
        self._git(root, "branch", "-D", "feat/pr-head")
        build_cmd, probe_out = self._probe_command()
        config_path = Path(root) / "project.yaml"
        config_path.write_text(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
            f"owner: acme\nrepo: tmp\ngates: [build]\nknobs:\n"
            f"  build_gate_cmd: {json.dumps(build_cmd)}\n"
            "policy_pack:\n  name: tmp\n  reports:\n    run_ledger: 'state/runs.jsonl'\n",
            encoding="utf-8",
        )
        with (
            patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
            patch("keel.github.pr_head_ref_oid", return_value=pr_head),
            patch("keel.github.ci_conclusion", return_value="SUCCESS"),
            patch("keel.github.ci_check_names", return_value=["CI"]),
            patch("keel.github.ci_workflow_names", return_value=["CI"]),
        ):
            rc, out, err = run(
                [
                    "ship",
                    str(config_path),
                    "--root",
                    root,
                    "--pr",
                    "1589",
                    "--live",
                    "--json",
                    "--append-ledger",
                    "--run-id",
                    "RUN-1589-WT",
                    "--capture-status",
                    "not-run",
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                ]
            )
        self.assertEqual(rc, 0, err + out)
        probe = json.loads(probe_out.read_text(encoding="utf-8"))
        self.assertNotEqual(Path(probe["cwd"]).resolve(), Path(root).resolve())
        self.assertEqual(probe["head"], pr_head)
        self.assertTrue(probe["has_core"])
        self.assertEqual(probe["readme"], "base\n")
        self.assertFalse(Path(probe["cwd"]).exists())
        worktrees = [
            line
            for line in self._git(root, "worktree", "list", "--porcelain").splitlines()
            if line.startswith("worktree ")
        ]
        self.assertEqual(len(worktrees), 1)
        records = ledger.read_records(Path(root) / "state/runs.jsonl")
        self.assertTrue(ledger.gates_pass_for_head(records, 1589, pr_head)[0])

    def test_ship_refuses_and_writes_no_gates_pass_when_worktree_creation_fails(self):
        root, _path, main_sha, pr_head, _expected = self._repo()
        build_cmd, probe_out = self._probe_command()
        config_path = Path(root) / "project.yaml"
        config_path.write_text(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
            f"owner: acme\nrepo: tmp\ngates: [build]\nknobs:\n"
            f"  build_gate_cmd: {json.dumps(build_cmd)}\n"
            "policy_pack:\n  name: tmp\n  reports:\n    run_ledger: 'state/runs.jsonl'\n",
            encoding="utf-8",
        )
        expected_msg = (
            f"checkout is at {main_sha}, PR head is {pr_head}; run from a worktree at {pr_head}"
        )
        failed = CommandResult(False, 128, "fatal: cannot add worktree")
        common = [
            "ship",
            str(config_path),
            "--root",
            root,
            "--pr",
            "1589",
            "--live",
            "--append-ledger",
            "--run-id",
            "RUN-1589-FAIL",
            "--capture-status",
            "not-run",
            "--approve-scope",
            "filesystem,git,github",
            "--operator",
            "tester",
        ]
        with (
            patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
            patch("keel.github.pr_head_ref_oid", return_value=pr_head),
            patch("keel.git.worktree_add_detached", return_value=failed),
        ):
            rc_json, out_json, _ = run([*common, "--json"])
            rc_text, out_text, err_text = run(common)
        self.assertEqual(rc_json, 1)
        payload = json.loads(out_json)
        self.assertEqual(payload["error"], expected_msg)
        self.assertNotIn("result", payload)
        self.assertEqual(rc_text, 1)
        self.assertEqual(out_text, "")
        self.assertIn(expected_msg, err_text)
        self.assertFalse(probe_out.exists())
        self.assertFalse((Path(root) / "state/runs.jsonl").exists())

        with (
            patch("keel.git.rev_parse", return_value=None),
            patch("keel.git.worktree_add_detached", return_value=failed),
            cli._ship_gate_cwd(root, pr_head) as (gate_cwd, gate_env, refusal),
        ):
            self.assertIsNone(gate_cwd)
            self.assertIsNone(gate_env)
            self.assertEqual(
                refusal,
                f"checkout is at unknown HEAD, PR head is {pr_head}; "
                f"run from a worktree at {pr_head}",
            )

    def test_ship_at_pr_head_runs_command_gates_in_checkout_without_worktree(self):
        root, _path, _main_sha, pr_head, _expected = self._repo()
        self._git(root, "checkout", "--force", "feat/pr-head")
        build_cmd, probe_out = self._probe_command()
        config_path = Path(root) / "project.yaml"
        config_path.write_text(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
            f"owner: acme\nrepo: tmp\ngates: [build]\nknobs:\n"
            f"  build_gate_cmd: {json.dumps(build_cmd)}\n",
            encoding="utf-8",
        )
        with (
            patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
            patch("keel.github.pr_head_ref_oid", return_value=pr_head),
            patch("keel.github.ci_conclusion", return_value="SUCCESS"),
            patch("keel.github.ci_check_names", return_value=["CI"]),
            patch("keel.github.ci_workflow_names", return_value=["CI"]),
            patch("keel.git.worktree_add_detached") as add_wt,
        ):
            rc, out, err = run(["ship", str(config_path), "--root", root, "--pr", "1589", "--json"])
        self.assertEqual(rc, 0, err + out)
        add_wt.assert_not_called()
        probe = json.loads(probe_out.read_text(encoding="utf-8"))
        self.assertEqual(Path(probe["cwd"]).resolve(), Path(root).resolve())
        self.assertEqual(probe["head"], pr_head)

    def test_ship_fetches_missing_pr_head_and_base_from_origin(self):
        with tempfile.TemporaryDirectory() as tmp:
            bare = Path(tmp) / "origin.git"
            seed = Path(tmp) / "seed"
            seed.mkdir()
            self._git(tmp, "init", "--bare", str(bare))
            self._git(str(seed), "init", "-b", "main")
            self._git(str(seed), "config", "user.email", "test@example.com")
            self._git(str(seed), "config", "user.name", "Test User")
            self._git(str(seed), "config", "commit.gpgsign", "false")
            (seed / "README.md").write_text("base\n", encoding="utf-8")
            self._git(str(seed), "add", "README.md")
            self._git(str(seed), "commit", "-m", "main")
            self._git(str(seed), "checkout", "-b", "release/v1")
            (seed / "release.txt").write_text("rel\n", encoding="utf-8")
            self._git(str(seed), "add", "release.txt")
            self._git(str(seed), "commit", "-m", "release base")
            self._git(str(seed), "checkout", "-b", "feat/stacked")
            src = seed / "src"
            src.mkdir()
            expected = []
            for i in range(self.PR_COUNT):
                rel = f"src/m{i}.py"
                (seed / rel).write_text(f"m = {i}\n", encoding="utf-8")
                expected.append(rel)
            self._git(str(seed), "add", "src")
            self._git(str(seed), "commit", "-m", "stacked pr")
            pr_head = self._git(str(seed), "rev-parse", "HEAD")

            self._git(str(seed), "remote", "add", "origin", str(bare))
            self._git(str(seed), "push", "origin", "main")

            # Clone before `release/v1` and `pr_head` exist on origin so neither is local.
            checkout = Path(tmp) / "checkout"
            self._git(tmp, "clone", "--single-branch", "--branch", "main", str(bare), str(checkout))
            self._git(str(seed), "push", "origin", "release/v1")
            self._git(str(seed), "push", "origin", "feat/stacked:refs/pull/42/head")
            self.assertIsNone(git.rev_parse(f"{pr_head}^{{commit}}", cwd=str(checkout)))
            config = checkout / "project.yaml"
            config.write_text(
                "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
                "owner: acme\nrepo: tmp\ngates: [build]\nknobs:\n  build_gate_cmd: 'true'\n",
                encoding="utf-8",
            )
            with (
                patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
                patch("keel.github.pr_base_ref_name", return_value="release/v1"),
                patch("keel.github.ci_conclusion", return_value="SUCCESS"),
                patch("keel.github.ci_check_names", return_value=["CI"]),
                patch("keel.github.ci_workflow_names", return_value=["CI"]),
            ):
                rc, out, err = run(
                    [
                        "ship",
                        str(config),
                        "--root",
                        str(checkout),
                        "--pr",
                        "42",
                        "--head-sha",
                        pr_head,
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0, err + out)
            res = json.loads(out)["result"]
            self.assertEqual(res["changed_file_count"], self.PR_COUNT)
            self.assertEqual(res["changed_files"], expected)

            # Second case: head is already local, but base branch is missing locally.
            self._git(str(checkout), "update-ref", "-d", "refs/remotes/origin/release/v1")
            with (
                patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
                patch("keel.github.pr_base_ref_name", return_value="release/v1"),
                patch("keel.github.ci_conclusion", return_value="SUCCESS"),
                patch("keel.github.ci_check_names", return_value=["CI"]),
                patch("keel.github.ci_workflow_names", return_value=["CI"]),
            ):
                rc2, out2, err2 = run(
                    [
                        "ship",
                        str(config),
                        "--root",
                        str(checkout),
                        "--pr",
                        "42",
                        "--head-sha",
                        pr_head,
                        "--json",
                    ]
                )
            self.assertEqual(rc2, 0, err2 + out2)
            self.assertEqual(json.loads(out2)["result"]["changed_files"], expected)

    def test_ship_refuses_when_pr_head_cannot_be_fetched_in_json_and_text(self):
        root, path, main_sha, _pr_head, _expected = self._repo()
        missing = "e" * 40
        expected_msg = (
            f"checkout is at {main_sha}, PR head is {missing}; run from a worktree at {missing}"
        )
        with (
            patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
            patch("keel.github.ci_conclusion", return_value="SUCCESS"),
            patch("keel.github.ci_check_names", return_value=["Core CI"]),
            patch("keel.github.ci_workflow_names", return_value=["Core CI"]),
        ):
            rc_json, out_json, _ = run(
                ["ship", path, "--root", root, "--pr", "1589", "--head-sha", missing, "--json"]
            )
            rc_text, out_text, err_text = run(
                ["ship", path, "--root", root, "--pr", "1589", "--head-sha", missing]
            )
        self.assertEqual(rc_json, 1)
        payload = json.loads(out_json)
        self.assertEqual(payload["error"], expected_msg)
        self.assertNotIn("result", payload)
        self.assertEqual(rc_text, 1)
        self.assertEqual(out_text, "")
        self.assertIn(expected_msg, err_text)

    def test_ledger_only_pull_request_uses_local_head_and_stays_fail_soft_when_absent(self):
        root, path, _main_sha, pr_head, expected = self._repo()
        rc_local, out_local, err_local = run(
            [
                "ship",
                path,
                "--root",
                root,
                "--pull-request",
                "1589",
                "--head-sha",
                pr_head,
                "--json",
            ]
        )
        self.assertEqual(rc_local, 0, err_local + out_local)
        self.assertEqual(json.loads(out_local)["result"]["changed_files"], expected)

        # Post-merge capture recording with a deleted/unfetched SHA stays fail-soft.
        rc_absent, out_absent, err_absent = run(
            [
                "ship",
                path,
                "--root",
                root,
                "--pull-request",
                "1589",
                "--head-sha",
                "d" * 40,
                "--json",
            ]
        )
        self.assertEqual(rc_absent, 0, err_absent + out_absent)
        self.assertEqual(json.loads(out_absent)["result"]["changed_file_count"], 0)

    def _python_pr_repo(self, *, extra_gates: list[str] | None = None) -> tuple[str, str, str, str]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = tmp.name
        self._git(root, "init", "-b", "main")
        self._git(root, "config", "user.email", "test@example.com")
        self._git(root, "config", "user.name", "Test User")
        self._git(root, "config", "commit.gpgsign", "false")
        (Path(root) / "pkg").mkdir()
        (Path(root) / "tests").mkdir()
        (Path(root) / "pkg" / "__init__.py").write_text("", encoding="utf-8")
        (Path(root) / "tests" / "__init__.py").write_text("", encoding="utf-8")
        (Path(root) / "pkg" / "calc.py").write_text(
            "def sign(x):\n    return 1\n", encoding="utf-8"
        )
        (Path(root) / "tests" / "test_calc.py").write_text(
            "import unittest\nfrom pkg import calc\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_pos(self):\n"
            "        self.assertEqual(calc.sign(5), 1)\n",
            encoding="utf-8",
        )
        # Committed on main, so the PR head and a detached gate worktree both
        # contain it. A relative path needs no cmd.exe quoting of a temp directory.
        (Path(root) / "run_tests.py").write_text(
            "import unittest\n"
            "suite = unittest.defaultTestLoader.discover('tests')\n"
            "ok = unittest.TextTestRunner(verbosity=1).run(suite).wasSuccessful()\n"
            "raise SystemExit(0 if ok else 1)\n",
            encoding="utf-8",
        )
        self._git(root, "add", "pkg", "tests", "run_tests.py")
        self._git(root, "commit", "-m", "main")
        main_sha = self._git(root, "rev-parse", "HEAD")

        self._git(root, "checkout", "-b", "feat/pr-head")
        (Path(root) / "tests" / "test_calc.py").write_text(
            "import unittest\nfrom pkg import calc\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_pos(self):\n"
            "        self.assertEqual(calc.sign(5), 1)\n\n"
            "    def test_neg(self):\n"
            "        self.assertEqual(calc.sign(-5), -1)\n",
            encoding="utf-8",
        )
        self._git(root, "add", "tests/test_calc.py")
        self._git(root, "commit", "-m", "test: cover negative sign")
        (Path(root) / "pkg" / "calc.py").write_text(
            "def sign(x):\n    if x < 0:\n        return -1\n    return 1\n",
            encoding="utf-8",
        )
        self._git(root, "add", "pkg/calc.py")
        self._git(root, "commit", "-m", "feat: handle negative sign")
        pr_head = self._git(root, "rev-parse", "HEAD")

        # Return checkout to main so HEAD differs from the PR head.
        self._git(root, "checkout", "main")
        gate_list = ["build", *(extra_gates or [])]
        test_cmd = self._shell_command([sys.executable, "run_tests.py"])
        loaded = yaml_helper.load(f"build_gate_cmd: {json.dumps(test_cmd)}\n")
        self.assertEqual(loaded["build_gate_cmd"], test_cmd)
        config = Path(root) / "project.yaml"
        config.write_text(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
            f"owner: acme\nrepo: tmp\ngates: {json.dumps(gate_list)}\nknobs:\n"
            f"  build_gate_cmd: {json.dumps(test_cmd)}\n"
            "policy_pack:\n  name: tmp\n  test_groups:\n    unit:\n"
            "      command: 'unittest'\n"
            "      paths: ['pkg/**', 'tests/**']\n"
            "      test_paths: ['tests/**']\n",
            encoding="utf-8",
        )
        return root, str(config), main_sha, pr_head

    def test_ship_tdd_order_reads_pr_head_when_checkout_differs(self):
        root, path, _main_sha, pr_head = self._python_pr_repo()
        with (
            patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
            patch("keel.github.pr_head_ref_oid", return_value=pr_head),
            patch("keel.github.ci_conclusion", return_value="SUCCESS"),
            patch("keel.github.ci_check_names", return_value=["CI"]),
            patch("keel.github.ci_workflow_names", return_value=["CI"]),
            patch.object(cli.git, "commit_log", wraps=git.commit_log) as commit_log,
        ):
            rc, out, err = run(["ship", path, "--root", root, "--pr", "1589", "--tdd", "--json"])
        self.assertEqual(rc, 0, err + out)
        commit_log.assert_called_once()
        self.assertEqual(commit_log.call_args.args[1], pr_head)
        res = json.loads(out)["result"]
        order = next(g for g in res["gate_outcomes"] if g["gate"] == "tdd-order")
        self.assertTrue(order["ok"])
        self.assertFalse(order.get("skipped", False))
        self.assertFalse(order.get("not_run", False))

    def test_ship_revert_check_reads_pr_head_when_checkout_differs(self):
        root, path, _main_sha, pr_head = self._python_pr_repo(extra_gates=["revert-check"])
        with (
            patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
            patch("keel.github.pr_head_ref_oid", return_value=pr_head),
            patch("keel.github.ci_conclusion", return_value="SUCCESS"),
            patch("keel.github.ci_check_names", return_value=["CI"]),
            patch("keel.github.ci_workflow_names", return_value=["CI"]),
            patch.object(cli.git, "revert_diff", wraps=git.revert_diff) as revert_diff,
            patch.object(cli.git, "rev_parse", wraps=git.rev_parse) as rev_parse,
            patch.object(
                cli.git, "worktree_add_detached", wraps=git.worktree_add_detached
            ) as add_wt,
        ):
            rc, out, err = run(["ship", path, "--root", root, "--pr", "1589", "--json"])
        self.assertEqual(rc, 0, err + out)
        revert_diff.assert_called_once()
        self.assertEqual(revert_diff.call_args.args[1], pr_head)
        self.assertTrue(any(c.args and c.args[0] == pr_head for c in rev_parse.call_args_list))
        self.assertEqual([c.args[1] for c in add_wt.call_args_list], [pr_head, pr_head])
        res = json.loads(out)["result"]
        rc_gate = next(g for g in res["gate_outcomes"] if g["gate"] == "revert-check")
        self.assertTrue(rc_gate["ok"])
        self.assertFalse(rc_gate.get("skipped", False))
        self.assertFalse(rc_gate.get("not_run", False))

    def test_ship_learning_sink_pins_resolved_pr_head_when_head_sha_omitted(self):
        root, _path, _main_sha, pr_head, _expected = self._repo()
        sink_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(sink_tmp.cleanup)
        config_path = Path(root) / "project.yaml"
        config_path.write_text(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
            "owner: acme\nrepo: tmp\ngates: [build]\nknobs:\n  build_gate_cmd: 'true'\n"
            "policy_pack:\n  name: tmp\n  reports:\n    run_ledger: 'state/runs.jsonl'\n"
            "  capture:\n    enabled: true\n    mode: extension\n    learning:\n"
            "      enabled: true\n      mode: create-learning\n      sink:\n"
            f"        kind: markdown-dir\n        path: {json.dumps(sink_tmp.name)}\n",
            encoding="utf-8",
        )
        with (
            patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
            patch("keel.github.pr_head_ref_oid", return_value=pr_head),
            patch("keel.github.ci_conclusion", return_value="SUCCESS"),
            patch("keel.github.ci_check_names", return_value=["CI"]),
            patch("keel.github.ci_workflow_names", return_value=["CI"]),
        ):
            rc, out, err = run(
                [
                    "ship",
                    str(config_path),
                    "--root",
                    root,
                    "--pr",
                    "1589",
                    "--live",
                    "--json",
                    "--append-ledger",
                    "--run-id",
                    "RUN-1589-SINK",
                    "--capture-status",
                    "applied",
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "tester",
                ]
            )
        self.assertEqual(rc, 0, err + out)
        record = json.loads(out)["result"]["run_ledger"]["record"]
        self.assertEqual(record["git"]["head_sha"], pr_head)
        artifact = Path(record["capture"]["artifact"])
        self.assertTrue(artifact.is_file())
        content = artifact.read_text(encoding="utf-8")
        self.assertIn(f"https://github.com/acme/tmp/blob/{pr_head}/core/f0.py", content)

    def test_ship_command_gates_isolate_git_env_and_forward_command_env(self):
        root, _path, _main_sha, pr_head, _expected = self._repo()
        build_cmd, probe_out = self._probe_command()
        config_path = Path(root) / "project.yaml"
        config_path.write_text(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
            f"owner: acme\nrepo: tmp\ngates: [build]\nknobs:\n"
            f"  build_gate_cmd: {json.dumps(build_cmd)}\n",
            encoding="utf-8",
        )
        leaked = {
            "GIT_DIR": str(Path(root) / ".git"),
            "GIT_WORK_TREE": root,
            "KEEL_TEST_KEEP": "present",
        }
        with (
            patch.dict(os.environ, leaked),
            patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
            patch("keel.github.pr_head_ref_oid", return_value=pr_head),
            patch("keel.github.ci_conclusion", return_value="SUCCESS"),
            patch("keel.github.ci_check_names", return_value=["CI"]),
            patch("keel.github.ci_workflow_names", return_value=["CI"]),
        ):
            rc, out, err = run(["ship", str(config_path), "--root", root, "--pr", "1589", "--json"])
        self.assertEqual(rc, 0, err + out)
        probe = json.loads(probe_out.read_text(encoding="utf-8"))
        self.assertNotEqual(Path(probe["cwd"]).resolve(), Path(root).resolve())
        self.assertEqual(probe["head"], pr_head)
        self.assertIsNone(probe["git_dir"])
        self.assertIsNone(probe["git_work_tree"])
        self.assertEqual(probe["keep"], "present")

        custom_env = {"KEEL_FORWARDED": "yes"}
        wt_cwd = os.path.join(root, "wt")
        spec = gates.GateSpec("build", "command", "test", "block", run="true")
        with patch("keel.runner.run_command", return_value=CommandResult(True, 0, "")) as run_cmd:
            cli._gate_runner(root, "", command_cwd=wt_cwd, command_env=custom_env)(spec)
        run_cmd.assert_called_once()
        self.assertEqual(run_cmd.call_args.kwargs["cwd"], wt_cwd)
        self.assertIs(run_cmd.call_args.kwargs["env"], custom_env)

    def test_ship_gate_cwd_removes_temporary_worktree_when_gate_raises(self):
        root, _path, _main_sha, pr_head, _expected = self._repo()
        recorded_cwd: list[str] = []
        with self.assertRaisesRegex(RuntimeError, "gate boom"):
            with cli._ship_gate_cwd(root, pr_head) as (gate_cwd, gate_env, refusal):
                self.assertIsNone(refusal)
                self.assertIsNotNone(gate_cwd)
                self.assertIsNotNone(gate_env)
                self.assertTrue(Path(gate_cwd).is_dir())
                recorded_cwd.append(gate_cwd)
                raise RuntimeError("gate boom")
        self.assertEqual(len(recorded_cwd), 1)
        self.assertFalse(Path(recorded_cwd[0]).exists())
        worktrees = [
            line
            for line in self._git(root, "worktree", "list", "--porcelain").splitlines()
            if line.startswith("worktree ")
        ]
        self.assertEqual(len(worktrees), 1)

    def test_ship_duplicate_capture_rerecord_command_pins_resolved_head(self):
        root, _path, _main_sha, pr_head, _expected = self._repo()
        config_path = Path(root) / "project.yaml"
        config_path.write_text(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\n"
            "owner: acme\nrepo: tmp\ngates: [build]\nknobs:\n  build_gate_cmd: 'true'\n"
            "policy_pack:\n  name: tmp\n  reports:\n    run_ledger: 'state/runs.jsonl'\n",
            encoding="utf-8",
        )
        common = [
            "ship",
            str(config_path),
            "--root",
            root,
            "--pr",
            "1589",
            "--live",
            "--json",
            "--append-ledger",
            "--capture-status",
            "skipped",
            "--capture-reason",
            "no-policy",
            "--approve-scope",
            "filesystem,git,github",
            "--operator",
            "tester",
        ]
        with (
            patch("keel.cli.runtime.detect", return_value=_merge_capability_report()),
            patch("keel.github.pr_head_ref_oid", return_value=pr_head),
            patch("keel.github.ci_conclusion", return_value="SUCCESS"),
            patch("keel.github.ci_check_names", return_value=["CI"]),
            patch("keel.github.ci_workflow_names", return_value=["CI"]),
        ):
            rc1, out1, err1 = run([*common, "--run-id", "RUN-1589-A"])
            rc2, out2, err2 = run([*common, "--run-id", "RUN-1589-B"])
        self.assertEqual(rc1, 0, err1 + out1)
        self.assertEqual(rc2, 0, err2 + out2)
        first = json.loads(out1)["result"]["run_ledger"]
        second = json.loads(out2)["result"]["run_ledger"]
        self.assertTrue(first["appended"])
        self.assertFalse(second["appended"])
        self.assertEqual(second["skipped"], "duplicate-capture-marker")
        self.assertEqual(second["existing_run_id"], "RUN-1589-A")
        self.assertIn(f"--head-sha {pr_head}", second["rerecord_command"])


if __name__ == "__main__":
    unittest.main()
