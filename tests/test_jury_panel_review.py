"""The jury panel *is* the tier-3 review, end to end (#1015).

Before this, a tier-3 pull request paid twice for the same reading: three host
reviewers under s7 and a four-agent panel under s8, with the panel's per-reviewer
ballots reaching no gate at all — ai-jury posted one consensus comment and kept
its ballots in the JSON report. `evidence.required_items` then demanded both, so
the cheapest way through was to run the panel and ignore it.

These tests drive the whole path the deliverable describes, through the CLI, with
no network: an ai-jury report goes in, one head-pinned `keel.review-verdict.v1`
per panelist comes out with real vendor provenance, the jury verdict stays as the
consensus record, and `keel evidence-verify` reads the result back as the review
it is. The two vendor scenarios are the issue's own acceptance criteria.
"""

from __future__ import annotations

import contextlib
import io
import json
import pathlib
import tempfile
import unittest
from unittest.mock import patch

from keel import cli, juryavail, runtime

#: A canned ``keel doctor --providers`` report in which the panel *is* staffable (#1066).
#: s7 probes provider availability before it dispatches the panel, and that probe is the
#: one machine-dependent input to the reviewer bench — so an offline suite has to supply
#: it, or these tests resolve one bench on a laptop with three agent CLIs installed and a
#: different one on a CI runner with none.
_STAFFED_PANEL_REPORT = {
    "schema_version": "keel.providers.v1",
    "providers": [
        {"name": "claude", "vendor": "claude", "available": True, "reason": "/usr/bin/claude"},
        {"name": "codex", "vendor": "codex", "available": True, "reason": "/usr/bin/codex"},
    ],
    "available": 2,
    "total": 2,
}

#: …and the `jury` binary s7 would dispatch, present and runnable. Both halves have to be
#: answered from memory: the probe asks the runner as well as the inventory (#1066 round 2),
#: and a suite that let the real `jury --doctor` run would resolve a different bench on a
#: machine that happens to have ai-jury installed.
_STAFFED_RUNNER = juryavail.Runner(True, "/usr/bin/jury (ai-jury 1.16.0)")

_NO_REAL_PROVIDER_PROBE: list = []


def setUpModule():
    """Answer the s7 panel-availability probe from memory, never from this machine."""
    _NO_REAL_PROVIDER_PROBE.extend(
        [
            patch("keel.providerprobe.collect", lambda *_a, **_kw: dict(_STAFFED_PANEL_REPORT)),
            patch("keel.providerprobe.probe_jury_runner", lambda **_kw: _STAFFED_RUNNER),
            patch("keel.github.pr_base_ref_name", lambda *_a, **_kw: None),
        ]
    )
    for entry in _NO_REAL_PROVIDER_PROBE:
        entry.start()


def tearDownModule():
    for entry in _NO_REAL_PROVIDER_PROBE:
        entry.stop()
    _NO_REAL_PROVIDER_PROBE.clear()


PROJECT = """
extends: keel
core_version: "^1.0"
base_branch: main
owner: acme
repo: widget
gates: [build]
knobs:
  build_gate_cmd: "true"
  tier3_globs: ["src/**"]
  team:
    review:
      by_tier:
        "3": jury
    jury: { mode: gating, min_vendors: 2 }
"""


#: The panelists' own ballots when every one of them approves.
_APPROVING_BALLOTS = ("APPROVE", "APPROVE", "APPROVE")


def _report(
    vendors: list[str],
    ballots: tuple[str, ...] = _APPROVING_BALLOTS,
    chair: str = "APPROVE",
    severity: str = "major",
) -> dict:
    """An ai-jury JSON report (schema 1.1) whose panelists carry ``vendors``.

    ``ballots`` are the three panelists' verdicts. They approve by default, because a
    ballot that requests changes is a review that requests changes, and the evidence
    gate holds on it (#1426) — which is the subject of one test here, not of all.
    """
    return {
        "schema_version": "1.1",
        "findings": [
            {
                "severity": severity,
                "file": "src/keel/review.py",
                "line": 42,
                "claim": "the closure path drops the jury post",
                "reviewer": "alpha",
            }
        ],
        "consensus": [
            {
                "representative": {
                    "severity": severity,
                    "file": "src/keel/review.py",
                    "line": 42,
                    "claim": "the closure path drops the jury post",
                    "reviewer": "alpha",
                },
                "reviewers": ["alpha"],
                "verification_status": "verified",
            }
        ],
        "reviewers": [
            {
                "name": name,
                "vendor": vendor,
                "model": f"{vendor}-model",
                "verdict": verdict,
                "findings": [0],
                "round1_ok": True,
                "verified_count": 1 if name == "alpha" else 0,
            }
            for name, vendor, verdict in zip(
                ("alpha", "beta", "gamma"),
                vendors,
                ballots,
                strict=True,
            )
        ]
        + [
            {
                "name": "chair",
                "role": "chair",
                "vendor": "openai",
                "model": "gpt-5",
                "verdict": chair,
            }
        ],
    }


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli.main(argv)
    return rc, out.getvalue(), err.getvalue()


def _capable():
    return runtime.CapabilityReport(
        (
            runtime.Capability("shell", True, "ok", "test"),
            runtime.Capability("gh", True, "ok", "test"),
            runtime.Capability("gh-auth", True, "ok", "test"),
        )
    )


class TestTheJuryIsTheReviewPanel(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = pathlib.Path(self._tmp.name)
        (self.root / "project.yaml").write_text(PROJECT, encoding="utf-8")
        (self.root / "empty.json").write_text("[]", encoding="utf-8")
        (self.root / "body.md").write_text("Closes #1", encoding="utf-8")

    def _write(self, name: str, value) -> str:
        path = self.root / name
        path.write_text(json.dumps(value), encoding="utf-8")
        return str(path)

    def _map_panel(self, vendors: list[str], **shape) -> dict:
        """Run `keel review --from-jury` and return its JSON result."""
        report = self._write("report.json", _report(vendors, **shape))
        with patch("keel.cli.runtime.detect", return_value=_capable()):
            rc, out, err = run(
                [
                    "review",
                    str(self.root / "project.yaml"),
                    "--root",
                    str(self.root),
                    "--pr",
                    "7",
                    "--from-jury",
                    report,
                    "--changed-file",
                    "src/keel/review.py",
                    "--head-sha",
                    "abc123",
                    "--run-id",
                    "run",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0, err)
        return json.loads(out)

    def _verify(self, posts: list[dict]) -> tuple[int, dict]:
        """Feed the planned comments back to `keel evidence-verify`."""
        comments = self._write(
            "comments.json",
            [
                {"body": post["body"], "author_association": "OWNER", "user": {"login": "orch"}}
                for post in posts
            ],
        )
        rc, out, err = run(
            [
                "evidence-verify",
                str(self.root / "project.yaml"),
                "--root",
                str(self.root),
                "--pr",
                "7",
                "--changed-file",
                "src/keel/review.py",
                "--head-sha",
                "abc123",
                "--pr-label",
                "keel:ship",
                "--pr-label",
                "agent:anthropic",
                "--pr-label",
                "model:opus",
                "--pr-body-file",
                str(self.root / "body.md"),
                "--pr-comments-json",
                comments,
                "--issue-comments-json",
                str(self.root / "empty.json"),
                "--pr-reviews-json",
                str(self.root / "empty.json"),
                "--phase",
                "pre-merge",
                "--require-distinct-vendors",
                "--json",
            ]
        )
        self.assertIn(rc, (0, 1), err)
        return rc, json.loads(out)

    def test_a_two_vendor_panel_of_three_satisfies_the_gate(self):
        """The issue's first acceptance criterion, driven through both commands."""
        result = self._map_panel(["anthropic", "google", "anthropic"])

        verdicts = [p for p in result["plan"]["posts"] if p["artifact"] == "review-verdict"]
        self.assertEqual(len(verdicts), 3)
        self.assertEqual(
            [line for post in verdicts for line in post["body"].splitlines() if "vendor:" in line],
            ["vendor: anthropic", "vendor: google", "vendor: anthropic"],
        )

        rc, report = self._verify(result["plan"]["posts"])

        self.assertEqual(rc, 0)
        self.assertEqual(report["verification"]["status"], "pass")
        self.assertEqual(report["verification"]["missing"], [])
        self.assertEqual(report["verification"]["findings"], [])
        self.assertEqual(
            [item["id"] for item in report["verification"]["results"]],
            ["review-verdict-1", "review-verdict-2", "review-verdict-3", "jury-verdict"],
        )

    def test_a_ballot_that_requests_changes_holds_the_gate(self):
        """A panelist's ballot is a review: one requesting changes holds the merge (#1426).

        `keel review --from-jury` still posts every ballot as it was cast — the jury's
        `REQUEST_CHANGES` and `COMMENT` reach the pull request as `Verdict:` lines — and
        the gate reads them. Before #1426 all three counted and this panel passed.
        """
        result = self._map_panel(
            ["anthropic", "google", "anthropic"],
            ballots=("REQUEST_CHANGES", "COMMENT", "APPROVE"),
            chair="REQUEST_CHANGES",
        )
        verdicts = [p for p in result["plan"]["posts"] if p["artifact"] == "review-verdict"]
        self.assertEqual(
            [line for post in verdicts for line in post["body"].splitlines() if "Verdict:" in line],
            ["Verdict: REQUEST_CHANGES", "Verdict: COMMENT", "Verdict: LGTM"],
        )

        rc, report = self._verify(result["plan"]["posts"])

        self.assertEqual(rc, 1)
        self.assertEqual(report["verification"]["status"], "fail")
        self.assertEqual(
            [
                f["message"]
                for f in report["verification"]["findings"]
                if f["id"] == "review-verdict-not-approved"
            ],
            [
                "alpha requests changes at abc123.",
                "beta does not approve at abc123 (verdict COMMENT).",
            ],
        )

    def test_ballots_with_only_minor_remarks_count_when_the_chair_approves(self):
        """#1500: two panelists who left only a minor finding no longer hold the merge.

        ai-jury casts ``COMMENT`` for a panelist whose worst upheld finding is minor or
        nit. The chair approved and nothing blocks, yet keel posted those ballots as
        ``Verdict: COMMENT`` and the gate refused to land the pull request.
        """
        result = self._map_panel(
            ["anthropic", "google", "openai"],
            ballots=("COMMENT", "COMMENT", "APPROVE"),
            severity="minor",
        )
        verdicts = [p for p in result["plan"]["posts"] if p["artifact"] == "review-verdict"]
        self.assertEqual(
            [line for post in verdicts for line in post["body"].splitlines() if "Verdict:" in line],
            ["Verdict: LGTM", "Verdict: LGTM", "Verdict: LGTM"],
        )

        rc, report = self._verify(result["plan"]["posts"])

        self.assertEqual(rc, 0, report["verification"]["findings"])
        self.assertEqual(report["verification"]["status"], "pass")

    def test_a_comment_ballot_carrying_a_major_finding_still_holds(self):
        """The same panel, but the finding is major: the ``COMMENT`` is not upgraded."""
        result = self._map_panel(
            ["anthropic", "google", "openai"],
            ballots=("COMMENT", "APPROVE", "APPROVE"),
        )
        rc, report = self._verify(result["plan"]["posts"])

        self.assertEqual(rc, 1)
        self.assertIn(
            "alpha does not approve at abc123 (verdict COMMENT).",
            [f["message"] for f in report["verification"]["findings"]],
        )

    def test_a_panel_whose_consensus_rejects_holds_the_gate(self):
        """#1429, scenario A: three approving ballots do not outvote a rejecting consensus.

        Before #1429 the gate checked the jury verdict's presence only, so this panel —
        every ballot `LGTM`, the chair `REQUEST_CHANGES` over a verified major — passed.
        """
        result = self._map_panel(["anthropic", "google", "anthropic"], chair="REQUEST_CHANGES")
        jury_post = next(p for p in result["plan"]["posts"] if p["artifact"] == "jury-verdict")
        self.assertIn("AI Jury verdict: REQUEST_CHANGES.", jury_post["body"])

        rc, report = self._verify(result["plan"]["posts"])

        self.assertEqual(rc, 1)
        verification = report["verification"]
        self.assertEqual(verification["status"], "fail")
        self.assertEqual(verification["counts"]["review_verdict"], 3)
        self.assertEqual(
            [(f["id"], f["severity"], f["message"]) for f in verification["findings"]],
            [
                (
                    "jury-verdict-not-approved",
                    "major",
                    "the jury's consensus at abc123 is REQUEST_CHANGES, not an approval.",
                )
            ],
        )

    def test_a_single_vendor_panel_of_three_fails_distinctness(self):
        """The issue's second criterion: one vendor three times is one opinion."""
        result = self._map_panel(["anthropic", "anthropic", "anthropic"])

        rc, report = self._verify(result["plan"]["posts"])

        self.assertEqual(rc, 1)
        self.assertEqual(report["verification"]["status"], "fail")
        finding = next(
            f for f in report["verification"]["findings"] if f["id"] == "review-vendor-distinctness"
        )
        self.assertEqual(finding["severity"], "major")
        # The panel's own rule, not the per-slot one: it names the span it found.
        self.assertIn("spans 1 distinct vendor(s), below the minimum of 2", finding["message"])

    def test_a_short_panel_never_shrinks_the_review_it_owes(self):
        """A short panel loses nothing from what it owes (#1014 round 3, #1015).

        A panel spanning one vendor is below `min_vendors`. On a tier whose panel
        is the whole review that changes **nothing** about the requirement: the
        bench does not move (only the surfaces that read the posted verdict ever
        learn the vendor count, so a moving bench would split the contract), all
        three ballots stay required, and the jury verdict stays required too —
        a short panel may not excuse itself from the consensus record that says
        it was short. The shortfall is reported by the vendor check above.
        """
        result = self._map_panel(["anthropic", "anthropic", "anthropic"])

        _rc, report = self._verify(result["plan"]["posts"])

        results = report["verification"]["results"]
        self.assertEqual(
            [item["id"] for item in results if item["kind"] == "review"],
            ["review-verdict-1", "review-verdict-2", "review-verdict-3"],
        )
        self.assertTrue(all(item["present"] for item in results if item["kind"] == "review"))
        self.assertIn("jury-verdict", [item["id"] for item in results])

    def test_the_panel_is_dispatched_once_not_beside_a_host_bench(self):
        """`keel ship --json` at tier-3: the reviewers are the panel, and only the panel."""
        rc, out, err = run(
            ["ship", str(self.root / "project.yaml"), "--root", str(self.root), "--json"]
        )

        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        assessment = data["result"]["assessment"]
        self.assertEqual(assessment["tier"], 3)
        reviewers = assessment["review_merge_contract"]["reviewers"]
        self.assertEqual(reviewers["source"], "jury")
        self.assertEqual(reviewers["panel"], "jury")
        self.assertEqual(reviewers["slots"], [])
        self.assertEqual(reviewers["focuses"], [])
        self.assertEqual(assessment["assignment"]["reviewers"], [])
        self.assertEqual(assessment["review_merge_contract"]["jury"]["mode"], "gating")


if __name__ == "__main__":
    unittest.main()
