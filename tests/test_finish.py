"""`keel finish` (#1505): the pure decision helpers, the bounded CI wait and the step chain.

The sub-commands (`review`, `ship`, `merge`) are not re-tested here: they keep their own
tests and their own refusals. What is pinned is that finish *calls* them, in order, stops at
the first refusal, never adds a bypass, and reports a CI timeout as a timeout.
"""

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
import unittest.mock as mock
from datetime import UTC, datetime, timedelta
from pathlib import Path

from keel import cli, finish, github, ledger
from keel.runner import CommandResult


def setUpModule():
    """`keel finish --pr` reads the pull request's base (#1585) and head (#1589).
    ``None`` keeps the fixture's ``base_branch`` and stays off a live ``gh``."""
    global _NO_REAL_PR_BASE, _NO_REAL_PR_HEAD
    _NO_REAL_PR_BASE = mock.patch("keel.github.pr_base_ref_name", lambda *_a, **_kw: None)
    _NO_REAL_PR_BASE.start()
    _NO_REAL_PR_HEAD = mock.patch("keel.github.pr_head_ref_oid", lambda *_a, **_kw: None)
    _NO_REAL_PR_HEAD.start()


def tearDownModule():
    _NO_REAL_PR_HEAD.stop()
    _NO_REAL_PR_BASE.stop()


def _run(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli.main(argv)
    return rc, out.getvalue(), err.getvalue()


def _ci(state, failing=(), pending=(), completed=None):
    ci = {"state": state, "failing_checks": list(failing), "pending_checks": list(pending)}
    if completed is not None:
        ci["check_completed_at"] = dict(completed)
    return ci


_EVIDENCE = ("keel evidence (verify)", "keel evidence (required)")
_BEFORE = "2026-12-14T10:00:00Z"
_VERDICT_AT = "2026-12-14T10:02:00Z"
_AFTER = "2026-12-14T10:05:00Z"


def _verdict(
    when=_VERDICT_AT,
    body="keel.review-verdict.v1\nhead: abc\n",
    association="OWNER",
):
    return {"body": body, "created_at": when, "author_association": association}


class TestPlanSteps(unittest.TestCase):
    def test_reviews_come_first_and_only_when_supplied(self):
        with_reviews = [s["name"] for s in finish.plan_steps(reviews=True)]
        without = [s["name"] for s in finish.plan_steps(reviews=False)]
        self.assertEqual(with_reviews, ["review", "ci", "window", "ship", "merge"])
        self.assertEqual(without, ["ci", "window", "ship", "merge"])

    def test_rerun_names_are_listed_on_the_ci_step_only(self):
        steps = finish.plan_steps(reviews=False, rerun=("lint",))
        self.assertEqual(steps[0]["rerun_flaky"], ["lint"])
        self.assertNotIn("rerun_flaky", steps[1])
        self.assertNotIn("rerun_flaky", finish.plan_steps(reviews=False)[0])

    def test_every_planned_step_carries_non_null_step_key(self):
        for reviews in (True, False):
            for step in finish.plan_steps(reviews=reviews):
                self.assertIn("step", step)
                self.assertEqual(step["step"], step["name"])


class TestTimeoutAccounting(unittest.TestCase):
    def test_sleep_is_the_interval_until_the_deadline_is_near(self):
        self.assertEqual(finish.next_sleep(30, 1800, 0), 30)
        self.assertEqual(finish.next_sleep(30, 1800, 1790), 10)

    def test_sleep_is_never_negative(self):
        self.assertEqual(finish.next_sleep(30, 100, 500), 0.0)

    def test_poll_cap_exceeds_the_polls_a_healthy_clock_needs(self):
        self.assertEqual(finish.poll_cap(100, 30), 4 + 3)
        self.assertEqual(finish.poll_cap(90, 30), 3 + 3)

    def test_read_failures_exhaust_at_the_limit(self):
        self.assertFalse(finish.read_failures_exhausted(finish.MAX_READ_FAILURES - 1))
        self.assertTrue(finish.read_failures_exhausted(finish.MAX_READ_FAILURES))


class TestCiDecision(unittest.TestCase):
    def decide(self, ci, **kw):
        kw.setdefault("elapsed", 0)
        kw.setdefault("timeout", 100)
        return finish.ci_decision(ci, **kw)

    def test_pass_and_no_checks_proceed(self):
        self.assertEqual(self.decide(_ci("pass"))["action"], "proceed")
        self.assertEqual(self.decide(_ci("no-checks"))["action"], "proceed")

    def test_no_checks_waits_for_the_workflows_to_register_then_proceeds(self):
        waiting = self.decide(_ci("no-checks"), elapsed=10, settle=120)
        self.assertEqual((waiting["action"], waiting["names"]), ("wait", []))
        at = self.decide(_ci("no-checks"), elapsed=120, settle=120)
        self.assertEqual(at["action"], "proceed")

    def test_no_checks_is_not_waited_on_by_default_nor_past_the_timeout(self):
        self.assertEqual(self.decide(_ci("no-checks"))["action"], "proceed")
        late = self.decide(_ci("no-checks"), elapsed=100, timeout=100, settle=500)
        self.assertEqual(late["action"], "proceed")

    def test_a_rerun_waits_while_anything_is_still_pending(self):
        ci = _ci("fail", failing=["flaky"], pending=["sibling"])
        got = self.decide(ci, rerun=["flaky"])
        self.assertEqual((got["action"], got["names"]), ("wait", ["sibling"]))
        late = self.decide(ci, rerun=["flaky"], elapsed=100)
        self.assertEqual(late["action"], "timeout")
        done = self.decide(_ci("fail", failing=["flaky"]), rerun=["flaky"])
        self.assertEqual(done["action"], "rerun")

    def test_a_pending_sibling_does_not_save_a_failure_that_is_not_rerunnable(self):
        got = self.decide(_ci("fail", failing=["real"], pending=["s"]), rerun=["flaky"])
        self.assertEqual(got["action"], "failed")

    def test_pending_waits_until_the_timeout_then_times_out(self):
        waiting = self.decide(_ci("pending", pending=["a"]), elapsed=99)
        self.assertEqual((waiting["action"], waiting["names"]), ("wait", ["a"]))
        at = self.decide(_ci("pending", pending=["a"]), elapsed=100)
        self.assertEqual((at["action"], at["names"]), ("timeout", ["a"]))

    def test_a_timeout_is_never_a_proceed_however_late(self):
        late = self.decide(_ci("pending", pending=["a"]), elapsed=10**6)
        self.assertEqual(late["action"], "timeout")

    def test_an_unrecognised_state_is_waited_on_not_passed(self):
        self.assertEqual(self.decide(None)["action"], "wait")
        self.assertEqual(self.decide({"state": "weird"})["action"], "wait")

    def test_a_failing_state_that_names_nothing_fails_instead_of_waiting(self):
        got = self.decide(_ci("fail"))
        self.assertEqual((got["action"], got["names"]), ("failed", []))

    def test_a_failure_fails_without_waiting_for_the_rest(self):
        got = self.decide(_ci("fail", failing=["a"], pending=["b"]))
        self.assertEqual((got["action"], got["names"]), ("failed", ["a"]))

    def test_an_allowed_failure_is_rerun_once(self):
        got = self.decide(_ci("fail", failing=["flaky"]), rerun=["flaky"])
        self.assertEqual((got["action"], got["names"]), ("rerun", ["flaky"]))

    def test_a_failure_already_rerun_fails(self):
        got = self.decide(_ci("fail", failing=["flaky"]), rerun=["flaky"], reran=["flaky"])
        self.assertEqual((got["action"], got["names"]), ("failed", ["flaky"]))

    def test_one_failure_not_allowed_fails_the_whole_wait(self):
        got = self.decide(_ci("fail", failing=["flaky", "real"]), rerun=["flaky"])
        self.assertEqual((got["action"], got["names"]), ("failed", ["flaky", "real"]))

    def test_the_name_must_match_exactly(self):
        got = self.decide(_ci("fail", failing=["flaky (3.12)"]), rerun=["flaky"])
        self.assertEqual(got["action"], "failed")

    def test_a_just_rerun_failure_is_waited_out_once(self):
        got = self.decide(_ci("fail", failing=["flaky"]), rerun=["flaky"], settling=["flaky"])
        self.assertEqual(got["action"], "wait")
        late = self.decide(
            _ci("fail", failing=["flaky"]), rerun=["flaky"], settling=["flaky"], elapsed=100
        )
        self.assertEqual(late["action"], "timeout")

    def test_a_settling_failure_beside_a_new_real_failure_fails(self):
        got = self.decide(
            _ci("fail", failing=["flaky", "real"]), rerun=["flaky"], settling=["flaky"]
        )
        self.assertEqual((got["action"], got["names"]), ("failed", ["real"]))


class TestStaleEvidence(unittest.TestCase):
    """#1591: a push-time evidence failure is not a verdict on the evidence."""

    def test_the_newest_header_verdict_wins_and_prose_does_not(self):
        comments = [
            {
                "body": "keel.review-verdict.v1\nhead: old\n",
                "created_at": "2026-12-14T09:00:00Z",
                "author_association": "OWNER",
            },
            {
                "body": "keel.jury-verdict.v1\nhead: abc\n",
                "created_at": "2026-12-14T10:02:00+00:00",
                "author_association": "COLLABORATOR",
            },
            {
                "body": "I quoted keel.review-verdict.v1 in prose\n",
                "created_at": "2026-12-14T12:00:00Z",
                "author_association": "OWNER",
            },
            {
                "body": "keel.review-verdict.v1\n",
                "created_at": "2026-12-14T08:00:00Z",
                "author_association": "MEMBER",
            },
            "not-a-comment",
            {
                "body": "keel.review-verdict.v1\n",
                "created_at": "not-a-time",
                "author_association": "OWNER",
            },
            {
                "body": "keel.review-verdict.v1\n",
                "created_at": "2026-12-14T10:00:00",
                "author_association": "OWNER",
            },
            {
                "body": None,
                "created_at": "2026-12-14T13:00:00Z",
                "author_association": "OWNER",
            },
            {
                "body": "keel.review-verdict.v1\n",
                "created_at": 12,
                "author_association": "OWNER",
            },
            {"created_at": "", "author_association": "OWNER"},
        ]
        got = finish.newest_verdict_at(comments)
        self.assertEqual(got.isoformat(), "2026-12-14T10:02:00+00:00")
        self.assertIsNone(finish.newest_verdict_at("nope"))
        self.assertIsNone(finish.newest_verdict_at([]))

    def test_only_a_strictly_earlier_evidence_failure_is_stale(self):
        verdict = finish.newest_verdict_at([_verdict()])
        ci = _ci(
            "fail",
            failing=["keel evidence (verify)", "keel evidence (required)", "lint"],
            completed={
                "keel evidence (verify)": _BEFORE,
                "keel evidence (required)": _VERDICT_AT,
                "lint": _BEFORE,
            },
        )
        self.assertEqual(
            finish.stale_evidence_names(ci, verdict),
            ["keel evidence (verify)"],
        )
        later = _ci(
            "fail",
            failing=["keel evidence (verify)"],
            completed={"keel evidence (verify)": _AFTER},
        )
        self.assertEqual(finish.stale_evidence_names(later, verdict), [])
        self.assertEqual(finish.stale_evidence_names(ci, None), [])
        self.assertEqual(finish.stale_evidence_names("nope", verdict), [])
        self.assertEqual(
            finish.stale_evidence_names(_ci("fail", failing=["keel evidence (verify)"]), verdict),
            [],
        )
        missing_stamp = _ci(
            "fail",
            failing=["keel evidence (verify)"],
            completed={"keel evidence (required)": _BEFORE},
        )
        self.assertEqual(finish.stale_evidence_names(missing_stamp, verdict), [])

    def test_an_untrusted_verdict_comment_does_not_move_the_clock(self):
        trusted = _verdict(association="member")
        later_untrusted = _verdict(when="2026-12-14T18:00:00Z", association="NONE")
        later_missing = {
            "body": "keel.review-verdict.v1\nhead: abc\n",
            "created_at": "2026-12-14T19:00:00Z",
        }
        got = finish.newest_verdict_at([later_untrusted, later_missing, trusted])
        self.assertEqual(got, datetime.fromisoformat("2026-12-14T10:02:00+00:00"))

    def test_a_naive_verdict_time_is_not_stale(self):
        ci = _ci(
            "fail",
            failing=["keel evidence (verify)"],
            completed={"keel evidence (verify)": _BEFORE},
        )
        naive = datetime(2026, 12, 14, 12, 0, 0)
        self.assertEqual(finish.stale_evidence_names(ci, naive), [])

    def test_a_non_utc_offset_is_compared_as_an_instant(self):
        # 12:00+03:00 is 09:00Z. Wall-clock order would disagree with the instant.
        got = finish.newest_verdict_at(
            [_verdict(when="2026-12-14T12:00:00+03:00", association="OWNER")]
        )
        self.assertEqual(got, datetime(2026, 12, 14, 9, 0, tzinfo=UTC))
        self.assertEqual(got.hour, 9)
        self.assertEqual(got.utcoffset(), timedelta(0))
        early = _ci(
            "fail",
            failing=["keel evidence (verify)"],
            completed={"keel evidence (verify)": "2026-12-14T08:30:00Z"},
        )
        late = _ci(
            "fail",
            failing=["keel evidence (verify)"],
            completed={"keel evidence (verify)": "2026-12-14T10:00:00Z"},
        )
        self.assertEqual(finish.stale_evidence_names(early, got), ["keel evidence (verify)"])
        self.assertEqual(finish.stale_evidence_names(late, got), [])

    def test_the_re_request_reason_links_the_run_once(self):
        text = finish.evidence_rerequest_reason("2 checks failing: a, b", ["9", "9"], "acme/tmp")
        self.assertEqual(
            text,
            "2 checks failing: a, b; re-requested once; still failing: "
            "https://github.com/acme/tmp/actions/runs/9",
        )
        bare = finish.evidence_rerequest_reason("1 check failing: a", ["9"], None)
        self.assertIn("run 9", bare)
        self.assertNotIn("https://", bare)


class TestArgvBuilders(unittest.TestCase):
    BYPASS = ("--hotfix", "--no-checkpoint-gate", "--operator-override", "--blocker-rule")

    def _all(self):
        consent = finish.consent_argv(["git", "github"], "tester", "explicit")
        kw = dict(path="p.yaml", root=".", pr=7, consent=consent)
        return {
            "review": finish.review_argv(issue=3, reviews="r.json", closure="c.json", **kw),
            "ship": finish.ship_argv(
                issue=3,
                run_id="R1",
                capture_status="applied",
                capture_reason="why",
                capture_artifact="a",
                implementer="claude",
                **kw,
            ),
            "merge": finish.merge_argv(
                issue=3, method="squash", transport="auto", run_id="R1", **kw
            ),
        }

    def test_no_step_ever_carries_a_bypass_flag(self):
        for name, argv in self._all().items():
            for flag in self.BYPASS:
                self.assertNotIn(flag, argv, name)

    def test_every_built_argv_parses_with_the_real_parser(self):
        parser = cli.build_parser()
        for name, argv in self._all().items():
            ns = parser.parse_args(argv)
            self.assertEqual(ns.pr, 7, name)
        ship_ns = parser.parse_args(self._all()["ship"])
        self.assertTrue(ship_ns.live)
        self.assertTrue(ship_ns.append_ledger)
        self.assertEqual(ship_ns.capture_status, "applied")
        self.assertTrue(parser.parse_args(self._all()["review"]).live)

    def test_optional_flags_are_omitted_when_unset(self):
        kw = dict(path="p.yaml", root=".", pr=7, consent=[])
        review = finish.review_argv(issue=None, reviews="r.json", closure=None, **kw)
        self.assertNotIn("--issue", review)
        self.assertNotIn("--closure", review)
        ship = finish.ship_argv(
            issue=3,
            run_id=None,
            capture_status=None,
            capture_reason=None,
            capture_artifact=None,
            implementer=None,
            **kw,
        )
        self.assertEqual(
            ship,
            ["ship", "p.yaml", "--root", ".", "--pr", "7", "--issue", "3", "--live"]
            + ["--append-ledger"],
        )
        merge = finish.merge_argv(issue=3, method="rebase", transport="rest", run_id=None, **kw)
        self.assertNotIn("--run-id", merge)
        self.assertIn("rebase", merge)

    def test_consent_flags_are_forwarded_to_every_step(self):
        for argv in self._all().values():
            self.assertIn("--approve-scope", argv)
            self.assertEqual(argv[argv.index("--operator") + 1], "tester")
            self.assertEqual(argv[argv.index("--consent-mode") + 1], "explicit")
        self.assertEqual(finish.consent_argv([], None, None), [])

    def test_ship_argv_forwards_head_sha_and_branch(self):
        kw = dict(path="p.yaml", root=".", pr=7, consent=[])
        ship = finish.ship_argv(
            issue=3,
            branch="feat/test",
            head_sha="deadbeef",
            run_id="R1",
            capture_status=None,
            capture_reason=None,
            capture_artifact=None,
            implementer=None,
            **kw,
        )
        self.assertIn("--head-sha", ship)
        self.assertEqual(ship[ship.index("--head-sha") + 1], "deadbeef")
        self.assertIn("--branch", ship)
        self.assertEqual(ship[ship.index("--branch") + 1], "feat/test")


class TestFailedCheckRuns(unittest.TestCase):
    def _runner(self, rows, *, rerun_ok=True, list_code=0, stderr=""):
        calls = []

        def fake(argv, **_kw):
            calls.append(argv)
            if argv[:3] == ["gh", "pr", "checks"]:
                text = rows if isinstance(rows, str) else json.dumps(rows)
                return subprocess.CompletedProcess(argv, list_code, text, stderr)
            return subprocess.CompletedProcess(argv, 0 if rerun_ok else 1, "", "boom")

        return fake, calls

    def _row(self, name="lint", bucket="fail", link="https://x/actions/runs/99/job/5"):
        return {"name": name, "bucket": bucket, "link": link}

    def test_maps_each_name_to_the_run_behind_it(self):
        fake, calls = self._runner(
            [self._row("a"), self._row("b", link="https://x/actions/runs/7/job/1"), self._row("c")]
        )
        runs, why = github.failed_check_runs(7, ["a", "b"], _run=fake)
        self.assertEqual((runs, why), ({"a": "99", "b": "7"}, None))
        self.assertEqual(len(calls), 1)

    def test_reads_the_rows_even_though_gh_exits_non_zero(self):
        fake, _ = self._runner([self._row()], list_code=8)
        self.assertEqual(github.failed_check_runs(7, ["lint"], _run=fake)[0], {"lint": "99"})

    def test_a_cancelled_job_counts_as_failed(self):
        fake, _ = self._runner([self._row(bucket="cancel")])
        self.assertEqual(github.failed_check_runs(7, ["lint"], _run=fake)[1], None)

    def test_unreadable_listing_is_reported_with_gh_s_own_words(self):
        for text, code in (("not json", 0), ("{}", 0), ("", 1)):
            fake, _ = self._runner(text, list_code=code, stderr="auth required")
            runs, why = github.failed_check_runs(7, ["lint"], _run=fake)
            self.assertEqual(runs, {})
            self.assertIn("could not list", why)
        self.assertIn("auth required", why)

    def test_empty_stdout_with_a_zero_exit_is_an_empty_listing(self):
        fake, _ = self._runner("")
        why = github.failed_check_runs(7, ["lint"], _run=fake)[1]
        self.assertIn("no failed GitHub Actions run", why)

    def test_only_a_failed_check_of_that_exact_name_is_found(self):
        for rows in (
            [self._row(name="lint (3.12)")],
            [self._row(bucket="pass")],
            ["junk"],
        ):
            fake, _ = self._runner(rows)
            runs, why = github.failed_check_runs(7, ["lint"], _run=fake)
            self.assertEqual(runs, {})
            self.assertIn("no failed GitHub Actions run", why)

    def test_a_check_without_an_actions_link_cannot_be_rerun(self):
        for link in ("https://ci.example/build/1", None):
            fake, _ = self._runner([self._row(link=link)])
            self.assertIn("no failed", github.failed_check_runs(7, ["lint"], _run=fake)[1])

    def test_rerun_run_reruns_the_failed_jobs(self):
        fake, calls = self._runner([])
        self.assertEqual(
            github.rerun_run("99", _run=fake), (True, "reran the failed jobs of run 99")
        )
        self.assertEqual(calls, [["gh", "run", "rerun", "99", "--failed"]])

    def test_a_failing_rerun_command_is_reported(self):
        fake, _ = self._runner([], rerun_ok=False)
        ok, detail = github.rerun_run("99", _run=fake)
        self.assertFalse(ok)
        self.assertIn("gh run rerun 99 failed: boom", detail)


class FinishCase(unittest.TestCase):
    """A project config, a fake clock and a scripted CI sequence."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.config = self._write("")
        self.now = 0.0
        self.sleeps = []
        self.snapshots = []
        self.invocations = []
        self.exit_codes = {}
        self.runs = mock.MagicMock(
            side_effect=lambda pr, names, cwd: ({n: "1" for n in names}, None)
        )
        self.rerun = mock.MagicMock(return_value=(True, "reran"))
        self.snapshot_patch = mock.patch(
            "keel.cli._merge_snapshot_over_best_transport", side_effect=self._snapshot
        )
        self.invoke_patch = mock.patch("keel.cli._finish_invoke", side_effect=self._invoke)
        patches = [
            mock.patch("keel.cli._finish_clock", side_effect=lambda: self.now),
            mock.patch("keel.cli._finish_sleep", side_effect=self._sleep),
            self.snapshot_patch,
            self.invoke_patch,
            mock.patch("keel.cli.github.failed_check_runs", self.runs),
            mock.patch("keel.cli.github.rerun_run", self.rerun),
        ]
        for p in patches:
            p.start()
            self.addCleanup(self._stop, p)

    @staticmethod
    def _stop(patcher):
        with contextlib.suppress(RuntimeError):  # already stopped by a test
            patcher.stop()

    def _write(self, extra):
        path = Path(self.dir) / "project.yaml"
        path.write_text(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\nrepo: tmp\n"
            f"gates: [build]\n{extra}knobs:\n  build_gate_cmd: 'true'\n",
            encoding="utf-8",
        )
        return str(path)

    def _sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def _snapshot(self, _args):
        item = self.snapshots.pop(0) if len(self.snapshots) > 1 else self.snapshots[0]
        if isinstance(item, Exception):
            raise item
        return "gh-graphql", {
            "ci": item,
            "head_sha": "abc",
            "branch": "feat/test-branch",
            "merge_state": "CLEAN",
        }

    def _invoke(self, argv, *, capture):
        self.invocations.append((argv, capture))
        code = self.exit_codes.get(argv[0], 0)
        if argv[0] == "ship" and code == 0 and "--head-sha" in argv:
            sha = argv[argv.index("--head-sha") + 1]
            pr = int(argv[argv.index("--pr") + 1])
            record = {
                "schema_version": ledger.LEDGER_SCHEMA_VERSION,
                "record_type": ledger.RECORD_TYPE_SHIP_RUN,
                "pull_request": {"number": pr},
                "git": {"head_sha": sha},
                "verdict": {"blocked": False},
                "gates": [{"gate": "build", "ok": True}],
            }
            ledger_path = Path(self.dir) / ledger.DEFAULT_LEDGER_PATH
            ledger.append_record(ledger_path, record)
        return {"exit_code": code}

    def finish(self, *extra, json_out=True):
        argv = ["finish", self.config, "--root", self.dir, "--pr", "7", "--issue", "3"]
        argv += list(extra) + (["--json"] if json_out else [])
        rc, out, err = _run(argv)
        return rc, (json.loads(out) if json_out else out), err

    def stages(self, doc):
        return [(s["name"], s["status"]) for s in doc["steps"]]


class TestFinishChain(FinishCase):
    def test_green_ci_runs_ci_window_ship_merge_in_order(self):
        self.snapshots = [_ci("pass")]
        rc, doc, _ = self.finish()
        self.assertEqual(rc, 0)
        self.assertEqual(doc["status"], "pass")
        self.assertEqual(
            self.stages(doc),
            [("ci", "pass"), ("window", "pass"), ("ship", "pass"), ("merge", "pass")],
        )
        self.assertEqual([a[0][0] for a in self.invocations], ["ship", "merge"])
        self.assertTrue(all(capture for _, capture in self.invocations))
        ship = self.invocations[0][0]
        self.assertIn("--head-sha", ship)
        self.assertEqual(ship[ship.index("--head-sha") + 1], "abc")
        self.assertIn("--branch", ship)
        self.assertEqual(ship[ship.index("--branch") + 1], "feat/test-branch")

    def test_reviews_are_posted_first_through_keel_review(self):
        self.snapshots = [_ci("pass")]
        rc, doc, _ = self.finish("--reviews", "r.json", "--closure", "c.json")
        self.assertEqual(rc, 0)
        self.assertEqual([a[0][0] for a in self.invocations], ["review", "ship", "merge"])
        review = self.invocations[0][0]
        self.assertEqual(review[review.index("--reviews") + 1], "r.json")
        self.assertIn("--live", review)

    def test_a_refused_review_stops_before_the_wait(self):
        self.exit_codes = {"review": 1}
        self.snapshots = [_ci("pass")]
        rc, doc, _ = self.finish("--reviews", "r.json")
        self.assertEqual(rc, 1)
        self.assertEqual((doc["stopped_at"], doc["status"]), ("review", "fail"))
        self.assertEqual(self.stages(doc), [("review", "fail")])
        self.assertIn("keel review refused", doc["reason"])

    def test_a_refused_ship_stops_before_the_merge(self):
        self.exit_codes = {"ship": 1}
        self.snapshots = [_ci("pass")]
        rc, doc, _ = self.finish()
        self.assertEqual(rc, 1)
        self.assertEqual(doc["stopped_at"], "ship")
        self.assertEqual([a[0][0] for a in self.invocations], ["ship"])

    def test_a_refused_merge_is_a_failure_and_no_bypass_is_tried(self):
        self.exit_codes = {"merge": 1}
        self.snapshots = [_ci("pass")]
        rc, doc, _ = self.finish()
        self.assertEqual(rc, 1)
        self.assertEqual((doc["stopped_at"], doc["status"]), ("merge", "fail"))
        self.assertEqual([a[0][0] for a in self.invocations], ["ship", "merge"])
        for argv, _ in self.invocations:
            for flag in ("--hotfix", "--no-checkpoint-gate", "--operator-override"):
                self.assertNotIn(flag, argv)

    def test_finish_offers_no_bypass_flag_of_its_own(self):
        for flag in ("--hotfix", "--no-checkpoint-gate", "--operator-override"):
            with self.assertRaises(SystemExit) as raised:
                _run(["finish", self.config, "--pr", "7", "--issue", "3", flag])
            self.assertEqual(raised.exception.code, 2, flag)

    def test_a_closed_merge_window_stops_before_ship_and_merge(self):
        self.config = self._write("timezone: Europe/Istanbul\nmerge_window: '07:00-01:30'\n")
        self.snapshots = [_ci("pass")]
        with mock.patch("keel.cli.window.is_merge_open", return_value=False):
            rc, doc, _ = self.finish()
        self.assertEqual(rc, 1)
        self.assertEqual((doc["status"], doc["stopped_at"]), ("window-closed", "window"))
        self.assertIn("not bypassed", doc["reason"])
        self.assertEqual(self.invocations, [])

    def test_an_open_merge_window_continues(self):
        self.config = self._write("timezone: Europe/Istanbul\nmerge_window: '07:00-01:30'\n")
        self.snapshots = [_ci("pass")]
        with mock.patch("keel.cli.window.is_merge_open", return_value=True):
            rc, doc, _ = self.finish()
        self.assertEqual(rc, 0)
        self.assertTrue(doc["steps"][1]["open"])

    def test_capture_status_defaults_to_not_run_so_ship_accepts_the_live_append(self):
        self.snapshots = [_ci("pass")]
        self.finish()
        ship = self.invocations[0][0]
        self.assertEqual(ship[ship.index("--capture-status") + 1], "not-run")

    def test_an_explicit_capture_status_is_forwarded(self):
        self.snapshots = [_ci("pass")]
        self.finish("--capture-status", "applied")
        ship = self.invocations[0][0]
        self.assertEqual(ship[ship.index("--capture-status") + 1], "applied")

    def test_ship_step_fails_when_no_gates_pass_recorded_for_head(self):
        self.snapshots = [_ci("pass")]
        with mock.patch("keel.cli._finish_invoke", return_value={"exit_code": 0}):
            rc, doc, _ = self.finish()
        self.assertEqual(rc, 1)
        self.assertEqual((doc["status"], doc["stopped_at"]), ("fail", "ship"))
        self.assertIn("ship recorded no gates-pass for head abc", doc["reason"])

    def test_ship_step_fails_when_ledger_is_invalid(self):
        self.snapshots = [_ci("pass")]
        with mock.patch(
            "keel.cli.ledger.read_records", side_effect=ledger.LedgerError("corrupted")
        ):
            rc, doc, _ = self.finish()
        self.assertEqual(rc, 1)
        self.assertEqual((doc["status"], doc["stopped_at"]), ("fail", "ship"))
        self.assertIn("invalid run ledger: corrupted", doc["reason"])

    def test_json_steps_carry_non_null_step_for_every_entry(self):
        self.snapshots = [_ci("pass")]
        rc, doc, _ = self.finish()
        self.assertEqual(rc, 0)
        for step in doc["steps"]:
            self.assertIn("step", step)
            self.assertEqual(step["step"], step["name"])

    def test_explicit_head_sha_and_branch_are_forwarded_to_ship(self):
        self.snapshots = [_ci("pass")]
        rc, doc, _ = self.finish("--head-sha", "explicit-sha", "--branch", "feat/explicit")
        self.assertEqual(rc, 0)
        ship_argv = self.invocations[0][0]
        self.assertEqual(ship_argv[ship_argv.index("--head-sha") + 1], "explicit-sha")
        self.assertEqual(ship_argv[ship_argv.index("--branch") + 1], "feat/explicit")

    def test_head_sha_and_branch_fall_back_to_local_git_when_snapshot_omits_them(self):
        self.snapshot_patch.stop()
        fake_snapshot = (
            "gh-graphql",
            {"ci": _ci("pass"), "head_sha": None, "branch": None, "merge_state": "CLEAN"},
        )
        with (
            mock.patch("keel.cli._merge_snapshot_over_best_transport", return_value=fake_snapshot),
            mock.patch("keel.github.pr_head_ref_oid", return_value="prsha999") as looked,
            mock.patch("keel.cli.git.rev_parse", return_value="gitsha123") as rev_parse,
            mock.patch("keel.cli.git.current_branch", return_value="local-branch"),
        ):
            rc, doc, _ = self.finish()
        self.assertEqual(rc, 0, doc)
        looked.assert_called_once_with(7, repo=None, cwd=self.dir)
        rev_parse.assert_not_called()
        ship = self.invocations[0][0]
        self.assertIn("--head-sha", ship)
        self.assertEqual(ship[ship.index("--head-sha") + 1], "prsha999")
        self.assertIn("--branch", ship)
        self.assertEqual(ship[ship.index("--branch") + 1], "local-branch")

    def test_wait_ci_does_not_fall_back_to_local_head_when_pr_is_known_and_head_unreadable(self):
        self.snapshot_patch.stop()
        fake_snapshot = (
            "gh-graphql",
            {"ci": _ci("pass"), "head_sha": None, "branch": "feat/pr", "merge_state": "CLEAN"},
        )
        with (
            mock.patch("keel.cli._merge_snapshot_over_best_transport", return_value=fake_snapshot),
            mock.patch("keel.github.pr_head_ref_oid", return_value=None) as looked,
            mock.patch("keel.cli.git.rev_parse", return_value="gitsha123") as rev_parse,
        ):
            rc, doc, _ = self.finish()
        self.assertEqual(rc, 1, doc)
        looked.assert_called_once_with(7, repo=None, cwd=self.dir)
        rev_parse.assert_not_called()
        ship = self.invocations[0][0]
        self.assertNotIn("--head-sha", ship)

    def test_wait_ci_falls_back_to_local_head_only_when_pr_is_not_known(self):
        self.snapshot_patch.stop()
        config = cli.cfg.load_config(self.config)
        args = cli.argparse.Namespace(
            pr=None,
            root=self.dir,
            transport="auto",
            ci_timeout=30,
            ci_interval=10,
            ci_settle=0,
            rerun_flaky=[],
            json=True,
            head_sha=None,
            branch=None,
        )
        fake_snapshot = (
            "gh-graphql",
            {"ci": _ci("pass"), "head_sha": None, "branch": "feat/local", "merge_state": "CLEAN"},
        )
        with (
            mock.patch("keel.cli._merge_snapshot_over_best_transport", return_value=fake_snapshot),
            mock.patch("keel.github.pr_head_ref_oid") as looked,
            mock.patch("keel.cli.git.rev_parse", return_value="gitsha123") as rev_parse,
        ):
            res = cli._finish_wait_ci(args, config)
        self.assertEqual(res["status"], "pass")
        self.assertEqual(args.head_sha, "gitsha123")
        looked.assert_not_called()
        rev_parse.assert_called_once_with("HEAD", cwd=self.dir)

    def test_closure_without_reviews_is_refused_before_anything_runs(self):
        rc, _, err = _run(["finish", self.config, "--pr", "7", "--issue", "3", "--closure", "c"])
        self.assertEqual(rc, 1)
        self.assertIn("needs --reviews", err)
        self.assertEqual(self.invocations, [])

    def test_missing_and_invalid_config(self):
        rc, _, err = _run(["finish", "/no/such.yaml", "--pr", "1", "--issue", "1"])
        self.assertEqual(rc, 1)
        self.assertIn("no such config", err)
        Path(self.config).write_text("not: [valid", encoding="utf-8")
        rc, _, err = _run(["finish", self.config, "--pr", "1", "--issue", "1"])
        self.assertEqual(rc, 1)
        self.assertTrue(err.strip())


class TestFinishDryRun(FinishCase):
    def test_json_dry_run_lists_the_plan_and_runs_nothing(self):
        rc, doc, _ = self.finish("--dry-run", "--reviews", "r.json", "--rerun-flaky", "lint")
        self.assertEqual(rc, 0)
        self.assertEqual(doc["status"], "dry-run")
        self.assertEqual(
            self.stages(doc),
            [
                ("review", "planned"),
                ("ci", "planned"),
                ("window", "planned"),
                ("ship", "planned"),
                ("merge", "planned"),
            ],
        )
        self.assertEqual(self.invocations, [])
        self.assertEqual(self.snapshots, [])

    def test_human_dry_run_prints_each_step(self):
        rc, out, _ = self.finish("--dry-run", json_out=False)
        self.assertEqual(rc, 0)
        self.assertIn("ci      wait for CI", out)
        self.assertIn("dry-run  PR #7: 4 steps, nothing run", out)
        self.assertNotIn("== keel finish", out)


class TestFinishCiWait(FinishCase):
    def test_pending_then_green_polls_until_pass(self):
        self.snapshots = [_ci("pending", pending=["a"]), _ci("pending", pending=["a"]), _ci("pass")]
        rc, doc, _ = self.finish("--ci-interval", "10")
        self.assertEqual(rc, 0)
        self.assertEqual(self.sleeps, [10, 10])
        self.assertEqual(doc["steps"][0]["polls"], 3)

    def test_still_pending_at_the_timeout_is_a_timeout_not_a_pass(self):
        self.snapshots = [_ci("pending", pending=["build", "lint"])]
        rc, doc, _ = self.finish("--ci-timeout", "50", "--ci-interval", "20")
        self.assertEqual(rc, 1)
        self.assertEqual((doc["status"], doc["stopped_at"]), ("timeout", "ci"))
        self.assertIn("timed out after 50s", doc["reason"])
        self.assertIn("2 checks still pending: build, lint", doc["reason"])
        self.assertEqual(self.sleeps, [20, 20, 10])
        self.assertEqual(self.invocations, [])

    def test_a_clock_that_never_advances_still_ends_in_a_timeout(self):
        self.snapshots = [_ci("pending", pending=["a"])]
        with mock.patch("keel.cli._finish_sleep"):  # the clock stays at 0
            rc, doc, _ = self.finish("--ci-timeout", "60", "--ci-interval", "30")
        self.assertEqual((rc, doc["status"]), (1, "timeout"))
        self.assertIn("poll limit reached", doc["reason"])
        self.assertEqual(doc["steps"][0]["polls"], finish.poll_cap(60, 30))
        self.assertEqual(self.invocations, [])

    def test_failing_checks_are_named_and_stop_the_chain(self):
        self.snapshots = [_ci("fail", failing=["unit", "lint"], pending=["slow"])]
        rc, doc, _ = self.finish()
        self.assertEqual((rc, doc["status"], doc["stopped_at"]), (1, "fail", "ci"))
        self.assertIn("2 checks failing: unit, lint", doc["reason"])
        self.assertEqual(self.sleeps, [])
        self.assertEqual(self.invocations, [])

    def test_no_checks_is_proceeded_on_only_after_the_settle_grace(self):
        self.snapshots = [_ci("no-checks")]
        rc, doc, _ = self.finish("--ci-interval", "30", "--ci-settle", "90")
        self.assertEqual(rc, 0)
        self.assertEqual(doc["steps"][0]["polls"], 4)  # waits at 0, 30, 60; goes on at 90
        self.assertEqual(self.sleeps, [30, 30, 30])

    def test_checks_that_appear_during_the_grace_are_waited_for(self):
        self.snapshots = [_ci("no-checks"), _ci("pending", pending=["build"]), _ci("pass")]
        rc, doc, _ = self.finish("--ci-interval", "10")
        self.assertEqual(rc, 0)
        self.assertEqual(doc["steps"][0]["polls"], 3)
        self.assertEqual(self.sleeps, [10, 10])

    def test_checks_that_appear_and_fail_during_the_grace_fail(self):
        self.snapshots = [_ci("no-checks"), _ci("fail", failing=["build"])]
        rc, doc, _ = self.finish("--ci-interval", "10")
        self.assertEqual((rc, doc["stopped_at"]), (1, "ci"))

    def test_a_zero_settle_proceeds_on_an_empty_set_at_once(self):
        self.snapshots = [_ci("no-checks")]
        rc, doc, _ = self.finish("--ci-settle", "0")
        self.assertEqual((rc, doc["steps"][0]["polls"]), (0, 1))

    def test_a_rerun_is_deferred_until_the_runs_siblings_finish(self):
        busy = _ci("fail", failing=["lint"], pending=["slow"])
        self.snapshots = [busy, busy, _ci("fail", failing=["lint"]), _ci("pass")]
        rc, doc, _ = self.finish("--rerun-flaky", "lint", "--ci-interval", "5")
        self.assertEqual(rc, 0)
        self.rerun.assert_called_once_with("1", cwd=self.dir)
        self.assertEqual(self.sleeps[:2], [5, 5])  # waited out two polls before the rerun
        self.assertEqual(doc["steps"][0]["polls"], 4)

    def test_a_deferred_rerun_that_never_becomes_possible_times_out(self):
        self.snapshots = [_ci("fail", failing=["lint"], pending=["slow"])]
        rc, doc, _ = self.finish(
            "--rerun-flaky", "lint", "--ci-timeout", "10", "--ci-interval", "5"
        )
        self.assertEqual((rc, doc["status"]), (1, "timeout"))
        self.rerun.assert_not_called()

    def test_a_stale_failure_is_waited_out_for_the_whole_settle_window(self):
        fail = _ci("fail", failing=["lint"])
        self.snapshots = [fail, fail, fail, fail, _ci("pass")]
        rc, doc, _ = self.finish(
            "--rerun-flaky", "lint", "--ci-interval", "5", "--ci-settle", "100"
        )
        self.assertEqual(rc, 0)
        self.assertEqual(doc["steps"][0]["polls"], 5)

    def test_a_failure_persisting_past_the_settle_window_fails(self):
        self.snapshots = [_ci("fail", failing=["lint"])]
        rc, doc, _ = self.finish("--rerun-flaky", "lint", "--ci-interval", "5", "--ci-settle", "12")
        self.assertEqual((rc, doc["stopped_at"]), (1, "ci"))
        self.assertEqual(doc["steps"][0]["polls"], 4)  # rerun at 0; stale at 5, 10; fails at 15

    def test_the_failing_step_reason_carries_the_sub_commands_own_message(self):
        self.snapshots = [_ci("pass")]

        def invoke(argv, *, capture):
            return {"exit_code": 1, "stderr": "noise\nmissing evidence: tests"}

        with mock.patch("keel.cli._finish_invoke", side_effect=invoke):
            rc, doc, _ = self.finish()
        self.assertEqual(doc["reason"], "keel ship refused (exit 1): missing evidence: tests")

    def test_a_named_flaky_check_is_rerun_once_then_waited_for(self):
        fail = _ci("fail", failing=["lint"])
        # old failure still shown right after the rerun, then pending, then green
        self.snapshots = [fail, fail, _ci("pending", pending=["lint"]), _ci("pass")]
        rc, doc, _ = self.finish("--rerun-flaky", "lint", "--ci-interval", "5")
        self.assertEqual(rc, 0)
        self.runs.assert_called_once_with(7, ["lint"], cwd=self.dir)
        self.rerun.assert_called_once_with("1", cwd=self.dir)
        self.assertEqual(doc["steps"][0]["reran"], ["lint"])

    def test_a_second_failure_after_the_rerun_fails(self):
        fail = _ci("fail", failing=["lint"])
        self.snapshots = [fail]
        rc, doc, _ = self.finish("--rerun-flaky", "lint", "--ci-interval", "5")
        self.assertEqual((rc, doc["stopped_at"]), (1, "ci"))
        self.rerun.assert_called_once()
        self.assertIn("lint", doc["reason"])
        self.assertEqual(doc["steps"][0]["reran"], ["lint"])

    def test_a_check_not_named_for_rerun_is_never_rerun(self):
        self.snapshots = [_ci("fail", failing=["unit"])]
        rc, doc, _ = self.finish("--rerun-flaky", "lint")
        self.assertEqual(rc, 1)
        self.rerun.assert_not_called()

    def test_a_failed_rerun_request_fails_the_step(self):
        self.rerun.return_value = (False, "gh run rerun 1 failed: boom")
        self.snapshots = [_ci("fail", failing=["lint"])]
        rc, doc, _ = self.finish("--rerun-flaky", "lint")
        self.assertEqual((rc, doc["stopped_at"]), (1, "ci"))
        self.assertIn("gh run rerun 1 failed", doc["reason"])
        self.assertEqual(doc["steps"][0]["reran"], [])

    def test_checks_that_cannot_be_matched_to_a_run_fail_the_step(self):
        self.runs.side_effect = lambda pr, names, cwd: ({}, "no failed GitHub Actions run found")
        self.snapshots = [_ci("fail", failing=["lint"])]
        rc, doc, _ = self.finish("--rerun-flaky", "lint")
        self.assertEqual((rc, doc["stopped_at"]), (1, "ci"))
        self.rerun.assert_not_called()

    def test_checks_of_one_actions_run_are_rerun_once_not_per_name(self):
        self.runs.side_effect = lambda pr, names, cwd: (
            {"a": "10", "b": "10", "c": "20"},
            None,
        )
        fail = _ci("fail", failing=["a", "b", "c"])
        self.snapshots = [fail, _ci("pass")]
        rc, doc, _ = self.finish("--rerun-flaky", "a", "--rerun-flaky", "b", "--rerun-flaky", "c")
        self.assertEqual(rc, 0)
        self.assertEqual([c.args for c in self.rerun.call_args_list], [("10",), ("20",)])
        self.assertEqual(doc["steps"][0]["reran"], ["a", "b", "c"])

    def test_a_rerun_that_fails_midway_still_reports_the_runs_already_rerun(self):
        self.runs.side_effect = lambda pr, names, cwd: ({"a": "10", "c": "20"}, None)
        self.rerun.side_effect = [(True, "ok"), (False, "boom")]
        self.snapshots = [_ci("fail", failing=["a", "c"])]
        rc, doc, _ = self.finish("--rerun-flaky", "a", "--rerun-flaky", "c")
        self.assertEqual((rc, doc["steps"][0]["reran"]), (1, ["a"]))

    def test_every_ci_result_carries_the_documented_keys(self):
        keys = {"status", "reason", "polls", "elapsed", "ci", "reran", "name", "step"}
        unreadable = cli._SnapshotFailed("gh-graphql", "boom")
        for snaps, extra in (
            ([_ci("pass")], []),
            ([_ci("fail", failing=["x"])], []),
            ([unreadable], []),
            ([_ci("pending", pending=["a"])], ["--ci-timeout", "5", "--ci-interval", "5"]),
        ):
            self.snapshots = snaps
            _, doc, _ = self.finish(*extra)
            self.assertEqual(set(doc["steps"][0]), keys)
        self.snapshots = [_ci("pending", pending=["a"])]
        with mock.patch("keel.cli._finish_sleep"):
            _, doc, _ = self.finish("--ci-timeout", "60", "--ci-interval", "30")
        self.assertEqual(set(doc["steps"][0]), keys)

    def _evidence_finish(self, *extra, comments, **ci_kw):
        self.config = self._write("owner: acme\n")
        with mock.patch("keel.cli._gh_json_list", return_value=comments) as fetched:
            rc, doc, err = self.finish(*extra, **ci_kw)
        return rc, doc, err, fetched

    def test_a_pre_verdict_evidence_failure_is_re_requested_once_then_passes(self):
        """#1591: verdicts posted after the evidence run must not stop finish."""
        fail = _ci("fail", failing=_EVIDENCE, completed=dict.fromkeys(_EVIDENCE, _BEFORE))
        self.snapshots = [fail, _ci("pass")]
        rc, doc, _, fetched = self._evidence_finish(
            "--reviews",
            "r.json",
            "--ci-interval",
            "5",
            comments=[_verdict()],
        )
        self.assertEqual(rc, 0, doc)
        self.assertEqual([a[0][0] for a in self.invocations], ["review", "ship", "merge"])
        self.runs.assert_called_once_with(7, list(_EVIDENCE), cwd=self.dir)
        self.rerun.assert_called_once_with("1", cwd=self.dir)
        ci = next(step for step in doc["steps"] if step["name"] == "ci")
        self.assertEqual(ci["reran"], list(_EVIDENCE))
        self.assertEqual(fetched.call_count, 1)

    def test_an_evidence_failure_after_the_verdict_still_fails_finish(self):
        fail = _ci("fail", failing=_EVIDENCE, completed=dict.fromkeys(_EVIDENCE, _AFTER))
        self.snapshots = [fail]
        rc, doc, _, _ = self._evidence_finish("--reviews", "r.json", comments=[_verdict()])
        self.assertEqual((rc, doc["stopped_at"]), (1, "ci"))
        self.rerun.assert_not_called()
        self.assertNotIn("re-requested", doc["reason"])
        self.assertEqual([a[0][0] for a in self.invocations], ["review"])

    def test_a_pre_verdict_evidence_failure_is_re_requested_at_most_once(self):
        fail = _ci("fail", failing=_EVIDENCE, completed=dict.fromkeys(_EVIDENCE, _BEFORE))
        self.snapshots = [fail]
        rc, doc, _, fetched = self._evidence_finish(
            "--reviews",
            "r.json",
            "--ci-interval",
            "5",
            "--ci-settle",
            "12",
            comments=[_verdict()],
        )
        self.assertEqual((rc, doc["stopped_at"]), (1, "ci"))
        self.rerun.assert_called_once_with("1", cwd=self.dir)
        self.assertEqual(fetched.call_count, 1)
        self.assertIn(
            "https://github.com/acme/tmp/actions/runs/1",
            doc["reason"],
        )
        self.assertIn("re-requested once", doc["reason"])

    def test_a_published_evidence_check_without_a_run_link_follows_the_verify_job(self):
        def runs(_pr, names, cwd):
            if list(names) == list(_EVIDENCE):
                return {}, "no failed GitHub Actions run found for check 'keel evidence (required)'"
            if list(names) == [finish.EVIDENCE_VERIFY_CHECK]:
                return {finish.EVIDENCE_VERIFY_CHECK: "9"}, None
            return {}, f"unexpected {names}"

        self.runs.side_effect = runs
        fail = _ci("fail", failing=_EVIDENCE, completed=dict.fromkeys(_EVIDENCE, _BEFORE))
        self.snapshots = [fail, _ci("pass")]
        rc, doc, _, _ = self._evidence_finish(
            "--reviews", "r.json", "--ci-interval", "5", comments=[_verdict()]
        )
        self.assertEqual(rc, 0, doc)
        self.rerun.assert_called_once_with("9", cwd=self.dir)
        self.assertEqual(self.runs.call_count, 2)

    def test_evidence_re_request_fails_when_the_verify_job_has_no_run(self):
        self.runs.side_effect = lambda pr, names, cwd: ({}, "no run")
        fail = _ci("fail", failing=_EVIDENCE, completed=dict.fromkeys(_EVIDENCE, _BEFORE))
        self.snapshots = [fail]
        rc, doc, _, _ = self._evidence_finish("--reviews", "r.json", comments=[_verdict()])
        self.assertEqual((rc, doc["stopped_at"]), (1, "ci"))
        self.rerun.assert_not_called()
        self.assertEqual(self.runs.call_count, 2)
        self.assertIn("no run", doc["reason"])

    def test_a_mixed_rerun_is_not_retried_as_evidence_only(self):
        self.runs.side_effect = lambda pr, names, cwd: ({}, "no run")
        fail = _ci(
            "fail",
            failing=["lint", finish.EVIDENCE_VERIFY_CHECK],
            completed={finish.EVIDENCE_VERIFY_CHECK: _BEFORE},
        )
        self.snapshots = [fail]
        rc, doc, _, _ = self._evidence_finish(
            "--reviews", "r.json", "--rerun-flaky", "lint", comments=[_verdict()]
        )
        self.assertEqual(rc, 1)
        self.rerun.assert_not_called()
        self.assertEqual(self.runs.call_count, 1)
        self.assertEqual(self.runs.call_args.args[1], ["lint", finish.EVIDENCE_VERIFY_CHECK])
        self.assertIn("no run", doc["reason"])

    def test_unreadable_verdicts_do_not_make_an_evidence_failure_stale(self):
        self.config = self._write("owner: acme\n")
        self.snapshots = [
            _ci("fail", failing=_EVIDENCE, completed=dict.fromkeys(_EVIDENCE, _BEFORE))
        ]
        with mock.patch("keel.cli._gh_json_list", side_effect=ValueError("gh api failed")):
            rc, doc, _ = self.finish("--reviews", "r.json")
        self.assertEqual((rc, doc["stopped_at"]), (1, "ci"))
        self.rerun.assert_not_called()

    def test_an_evidence_failure_without_a_completion_time_is_not_stale(self):
        self.snapshots = [_ci("fail", failing=[finish.EVIDENCE_VERIFY_CHECK])]
        rc, doc, _, _ = self._evidence_finish("--reviews", "r.json", comments=[_verdict()])
        self.assertEqual((rc, doc["stopped_at"]), (1, "ci"))
        self.rerun.assert_not_called()

    def test_a_failed_evidence_rerun_names_the_run_when_the_repo_is_unknown(self):
        self.snapshots = [_ci("fail", failing=[finish.EVIDENCE_VERIFY_CHECK])]
        rc, doc, _ = self.finish(
            "--rerun-flaky",
            finish.EVIDENCE_VERIFY_CHECK,
            "--ci-interval",
            "5",
            "--ci-settle",
            "12",
        )
        self.assertEqual(rc, 1)
        self.rerun.assert_called_once()
        self.assertIn("re-requested once", doc["reason"])
        self.assertIn("run 1", doc["reason"])
        self.assertNotIn("https://", doc["reason"])

    def test_required_keeps_waiting_past_settle_while_verify_is_pending(self):
        """#1591: a queued or in-progress verify rerun is not a failure of required."""
        stale = _ci("fail", failing=list(_EVIDENCE), completed=dict.fromkeys(_EVIDENCE, _BEFORE))
        mid = _ci(
            "fail",
            failing=[finish.EVIDENCE_REQUIRED_CHECK],
            pending=[finish.EVIDENCE_VERIFY_CHECK],
            completed={finish.EVIDENCE_REQUIRED_CHECK: _BEFORE},
        )
        self.snapshots = [stale, mid, _ci("pass")]
        rc, doc, _, _ = self._evidence_finish(
            "--reviews",
            "r.json",
            "--ci-interval",
            "5",
            "--ci-settle",
            "0",
            "--ci-timeout",
            "60",
            comments=[_verdict()],
        )
        self.assertEqual(rc, 0, doc)
        self.rerun.assert_called_once_with("1", cwd=self.dir)
        ci = next(step for step in doc["steps"] if step["name"] == "ci")
        self.assertEqual(ci["polls"], 3)
        self.assertEqual(ci["status"], "pass")

    def test_a_pending_verify_past_settle_times_out_and_does_not_pass(self):
        stale = _ci("fail", failing=list(_EVIDENCE), completed=dict.fromkeys(_EVIDENCE, _BEFORE))
        mid = _ci(
            "fail",
            failing=[finish.EVIDENCE_REQUIRED_CHECK],
            pending=[finish.EVIDENCE_VERIFY_CHECK],
            completed={finish.EVIDENCE_REQUIRED_CHECK: _BEFORE},
        )
        self.snapshots = [stale, mid]
        rc, doc, _, _ = self._evidence_finish(
            "--reviews",
            "r.json",
            "--ci-interval",
            "5",
            "--ci-settle",
            "0",
            "--ci-timeout",
            "20",
            comments=[_verdict()],
        )
        self.assertEqual((rc, doc["status"], doc["stopped_at"]), (1, "timeout", "ci"))
        self.assertIn("timed out", doc["reason"])
        self.assertNotEqual(doc["status"], "pass")
        self.rerun.assert_called_once()
        ci = next(step for step in doc["steps"] if step["name"] == "ci")
        self.assertGreater(ci["polls"], 2)

    def test_one_evidence_re_request_covers_a_check_that_shows_up_later(self):
        """#1591: one evidence re-request per finish run, not one per check name."""
        verify = _ci(
            "fail",
            failing=[finish.EVIDENCE_VERIFY_CHECK],
            completed={finish.EVIDENCE_VERIFY_CHECK: _BEFORE},
        )
        both = _ci(
            "fail",
            failing=list(_EVIDENCE),
            completed=dict.fromkeys(_EVIDENCE, _BEFORE),
        )
        self.snapshots = [verify, both]
        rc, doc, _, _ = self._evidence_finish(
            "--reviews",
            "r.json",
            "--ci-interval",
            "5",
            "--ci-settle",
            "100",
            "--ci-timeout",
            "15",
            comments=[_verdict()],
        )
        self.assertEqual(self.rerun.call_count, 1)
        self.assertEqual((rc, doc["status"]), (1, "fail"))

    def test_a_cleared_verify_does_not_earn_a_re_request_of_required(self):
        verify = _ci(
            "fail",
            failing=[finish.EVIDENCE_VERIFY_CHECK],
            completed={finish.EVIDENCE_VERIFY_CHECK: _BEFORE},
        )
        required = _ci(
            "fail",
            failing=[finish.EVIDENCE_REQUIRED_CHECK],
            completed={finish.EVIDENCE_REQUIRED_CHECK: _BEFORE},
        )
        self.snapshots = [verify, required]
        rc, doc, _, _ = self._evidence_finish(
            "--reviews",
            "r.json",
            "--ci-interval",
            "5",
            "--ci-settle",
            "0",
            comments=[_verdict()],
        )
        self.assertEqual(self.rerun.call_count, 1)
        self.assertEqual((rc, doc["status"]), (1, "fail"))
        self.assertEqual(self.runs.call_count, 1)

    def test_a_mixed_flaky_and_evidence_rerun_uses_the_verify_run(self):
        def runs(_pr, names, cwd):
            names = list(names)
            if finish.EVIDENCE_REQUIRED_CHECK in names:
                return {}, (
                    "no failed GitHub Actions run found for check 'keel evidence (required)'"
                )
            return {
                name: "9" if name in finish.EVIDENCE_CHECK_NAMES else "4" for name in names
            }, None

        self.runs.side_effect = runs
        fail = _ci(
            "fail",
            failing=["lint", *list(_EVIDENCE)],
            completed=dict.fromkeys(_EVIDENCE, _BEFORE),
        )
        self.snapshots = [fail, _ci("pass")]
        rc, doc, _, _ = self._evidence_finish(
            "--reviews",
            "r.json",
            "--rerun-flaky",
            "lint",
            "--ci-interval",
            "5",
            comments=[_verdict()],
        )
        self.assertEqual(rc, 0, doc)
        self.assertEqual(
            [list(c.args[1]) for c in self.runs.call_args_list],
            [
                ["lint", finish.EVIDENCE_VERIFY_CHECK, finish.EVIDENCE_REQUIRED_CHECK],
                ["lint", finish.EVIDENCE_VERIFY_CHECK],
            ],
        )
        self.assertEqual([c.args[0] for c in self.rerun.call_args_list], ["4", "9"])

    def test_a_verify_only_re_request_queries_checks_once(self):
        self.runs.side_effect = lambda pr, names, cwd: ({}, "no run")
        fail = _ci(
            "fail",
            failing=[finish.EVIDENCE_VERIFY_CHECK],
            completed={finish.EVIDENCE_VERIFY_CHECK: _BEFORE},
        )
        self.snapshots = [fail]
        rc, doc, _, _ = self._evidence_finish("--reviews", "r.json", comments=[_verdict()])
        self.assertEqual((rc, doc["stopped_at"]), (1, "ci"))
        self.assertEqual(self.runs.call_count, 1)
        self.assertEqual(list(self.runs.call_args.args[1]), [finish.EVIDENCE_VERIFY_CHECK])
        self.rerun.assert_not_called()
        self.assertIn("no run", doc["reason"])

    def test_only_required_without_an_actions_link_stops(self):
        """A green verify job beside a red published check stops; it does not pass."""
        self.runs.side_effect = lambda pr, names, cwd: (
            {},
            "no failed GitHub Actions run found for check 'keel evidence (required)'",
        )
        fail = _ci(
            "fail",
            failing=[finish.EVIDENCE_REQUIRED_CHECK],
            completed={finish.EVIDENCE_REQUIRED_CHECK: _BEFORE},
        )
        self.snapshots = [fail]
        rc, doc, _, _ = self._evidence_finish("--reviews", "r.json", comments=[_verdict()])
        self.assertEqual((rc, doc["status"], doc["stopped_at"]), (1, "fail", "ci"))
        self.assertNotEqual(doc["status"], "pass")
        self.rerun.assert_not_called()
        self.assertEqual(self.runs.call_count, 1)
        self.assertEqual(list(self.runs.call_args.args[1]), [finish.EVIDENCE_REQUIRED_CHECK])
        self.assertIn("no failed", doc["reason"])

    def test_the_failure_reason_names_the_evidence_run_only_while_evidence_is_failing(self):
        first = _ci(
            "fail",
            failing=["lint", *list(_EVIDENCE)],
            completed=dict.fromkeys(_EVIDENCE, _BEFORE),
        )
        later = _ci("fail", failing=["lint"])
        self.snapshots = [first, later]
        rc, doc, _, _ = self._evidence_finish(
            "--reviews",
            "r.json",
            "--rerun-flaky",
            "lint",
            "--ci-interval",
            "5",
            "--ci-settle",
            "0",
            comments=[_verdict()],
        )
        self.assertEqual((rc, doc["status"]), (1, "fail"))
        self.rerun.assert_called()
        self.assertIn("lint", doc["reason"])
        self.assertNotIn("re-requested", doc["reason"])
        self.assertNotIn("actions/runs", doc["reason"])

    def test_an_untrusted_comment_does_not_re_request_a_real_failure(self):
        fail = _ci("fail", failing=list(_EVIDENCE), completed=dict.fromkeys(_EVIDENCE, _AFTER))
        self.snapshots = [fail]
        rc, doc, _, _ = self._evidence_finish(
            "--reviews",
            "r.json",
            comments=[
                _verdict(),
                _verdict(when="2026-12-14T18:00:00Z", association="NONE"),
            ],
        )
        self.assertEqual((rc, doc["stopped_at"]), (1, "ci"))
        self.rerun.assert_not_called()
        self.assertNotIn("re-requested", doc["reason"])

    def test_verdicts_are_loaded_once_while_a_stale_rerun_waits(self):
        waiting = _ci(
            "fail",
            failing=list(_EVIDENCE),
            pending=["slow"],
            completed=dict.fromkeys(_EVIDENCE, _BEFORE),
        )
        ready = _ci(
            "fail",
            failing=list(_EVIDENCE),
            completed=dict.fromkeys(_EVIDENCE, _BEFORE),
        )
        self.snapshots = [waiting, waiting, ready, _ci("pass")]
        rc, doc, _, fetched = self._evidence_finish(
            "--reviews", "r.json", "--ci-interval", "5", comments=[_verdict()]
        )
        self.assertEqual(rc, 0, doc)
        self.assertEqual(fetched.call_count, 1)
        self.rerun.assert_called_once_with("1", cwd=self.dir)

    def test_one_unreadable_snapshot_is_retried(self):
        self.snapshots = [cli._SnapshotFailed("gh-graphql", "boom"), _ci("pass")]
        rc, doc, _ = self.finish("--ci-interval", "5")
        self.assertEqual(rc, 0)
        self.assertEqual(self.sleeps, [5])

    def test_repeated_unreadable_snapshots_fail_the_step(self):
        self.snapshots = [cli._SnapshotFailed("gh-graphql", "boom")]
        rc, doc, _ = self.finish("--ci-interval", "5")
        self.assertEqual((rc, doc["status"], doc["stopped_at"]), (1, "fail", "ci"))
        self.assertIn("could not read CI state: boom", doc["reason"])
        self.assertEqual(doc["steps"][0]["polls"], finish.MAX_READ_FAILURES)

    def test_an_unreadable_snapshot_past_the_deadline_fails_instead_of_sleeping(self):
        self.now = 0.0
        self.snapshots = [_ci("pending", pending=["a"]), cli._SnapshotFailed("rest", "boom")]
        rc, doc, _ = self.finish("--ci-timeout", "10", "--ci-interval", "10")
        self.assertEqual((rc, doc["status"]), (1, "timeout"))
        self.assertIn("could not read CI state", doc["reason"])
        self.assertEqual(self.sleeps, [10])

    def test_human_output_shows_each_poll_and_the_outcome(self):
        self.snapshots = [_ci("pending", pending=["a"]), _ci("pass")]
        rc, out, _ = self.finish("--ci-interval", "5", json_out=False)
        self.assertEqual(rc, 0)
        self.assertIn("== keel finish: ci ==", out)
        self.assertIn("ci poll 1 (0s): 1 check still pending: a", out)
        self.assertIn("keel finish — pass  PR #7 merged", out)
        self.assertTrue(all(not capture for _, capture in self.invocations))

    def test_the_passing_poll_says_so_instead_of_naming_a_merge_state(self):
        for ci, said in (
            (_ci("pass"), "all checks passing"),
            (_ci("no-checks"), "no checks reported"),
        ):
            self.snapshots = [ci]
            _, out, _ = self.finish(json_out=False)
            self.assertIn(f"ci poll 1 (0s): {said}", out)
            self.assertNotIn("UNSTABLE", out)

    def test_a_state_naming_no_check_is_summarised_by_its_state(self):
        self.snapshots = [{"state": "weird"}, _ci("pass")]
        _, out, _ = self.finish("--ci-interval", "5", json_out=False)
        self.assertIn("ci poll 1 (0s): CI state is weird", out)
        self.assertNotIn("UNSTABLE", out)

    def test_human_failure_output_names_the_step_and_reason(self):
        self.snapshots = [_ci("pending", pending=["a"])]
        rc, out, _ = self.finish("--ci-timeout", "5", "--ci-interval", "5", json_out=False)
        self.assertEqual(rc, 1)
        self.assertIn("keel finish — timeout  PR #7 stopped at ci", out)
        self.assertIn("reason : timed out after 5s", out)


class TestFinishAgainstTheRealHandlers(FinishCase):
    """What the patched tests above cannot see: the real `ship` and the real snapshot reader."""

    def test_the_documented_minimal_command_is_accepted_by_the_real_ship(self):
        shipped = {}

        def invoke(argv, *, capture):
            if argv[0] != "ship":
                return {"exit_code": 0}
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(argv)
            shipped.update(code=code, out=out.getvalue(), err=err.getvalue())
            return {"exit_code": code}

        subprocess.run(["git", "init", "-q", self.dir], check=True)
        report = cli.runtime.CapabilityReport(
            tuple(
                cli.runtime.Capability(n, True, "ok", "test")
                for n in ("shell", "git", "worktree", "gh", "gh-auth")
            )
        )
        self.snapshots = [_ci("pass")]
        with (
            mock.patch("keel.cli._finish_invoke", side_effect=invoke),
            mock.patch("keel.cli.runtime.detect", return_value=report),
            mock.patch("keel.cli.github.ci_conclusion", return_value="SUCCESS"),
            mock.patch("keel.cli.github.ci_check_names", return_value=["build"]),
            mock.patch("keel.cli.github.pr_labels", return_value=None),
            mock.patch("keel.cli.github.pr_files", return_value=[]),
            mock.patch("keel.cli.github.pr_state", return_value="OPEN"),
            mock.patch("keel.cli.git.rev_parse", return_value="abc"),
        ):
            rc, doc, _ = self.finish("--approve-scope", "filesystem,git,github", "--operator", "t")
        self.assertNotIn("--capture-status is required", shipped["out"] + shipped["err"])
        self.assertEqual(shipped["code"], 0, shipped["out"][-400:] + shipped["err"])
        self.assertEqual(rc, 0, doc)

    def _gh(self, answers):
        seen = []

        def fake(argv, **_kw):
            seen.append(argv)
            text = next((v for k, v in answers.items() if k in " ".join(argv)), "[]")
            return CommandResult(True, 0, text, stdout=text)

        return seen, fake

    def test_the_real_snapshot_reader_accepts_the_namespace_the_wait_builds(self):
        rollup = [{"name": "build", "status": "COMPLETED", "conclusion": "SUCCESS"}]
        payload = {
            "headRefOid": "abc",
            "headRefName": "feat/graphql-branch",
            "mergeStateStatus": "CLEAN",
            "statusCheckRollup": rollup,
        }
        seen, fake = self._gh({"pr view": json.dumps(payload)})
        self.snapshot_patch.stop()
        with (
            mock.patch("keel.cli._finish_invoke", side_effect=self._invoke),
            mock.patch("keel.github.run_argv", side_effect=fake),
        ):
            rc, doc, _ = self.finish()
        self.assertEqual(rc, 0, doc)
        self.assertEqual(
            seen[0],
            [
                "gh",
                "pr",
                "view",
                "7",
                "--json",
                "headRefOid,headRefName,mergeStateStatus,statusCheckRollup",
            ],
        )
        self.assertEqual(doc["steps"][0]["ci"]["state"], "pass")
        ship = self.invocations[0][0]
        self.assertIn("--head-sha", ship)
        self.assertEqual(ship[ship.index("--head-sha") + 1], "abc")
        self.assertIn("--branch", ship)
        self.assertEqual(ship[ship.index("--branch") + 1], "feat/graphql-branch")

    def test_the_real_snapshot_reader_over_rest_also_accepts_it(self):
        pull = {
            "head": {"sha": "abc", "ref": "feat/rest-branch"},
            "mergeable_state": "clean",
        }
        empty = {"check_runs": [], "total_count": 0}
        seen, fake = self._gh(
            {"check-runs": json.dumps(empty), "pulls/7": json.dumps(pull), "status": "[]"}
        )
        self.snapshot_patch.stop()
        with (
            mock.patch("keel.cli._finish_invoke", side_effect=self._invoke),
            mock.patch("keel.github.run_argv", side_effect=fake),
        ):
            rc, doc, _ = self.finish("--transport", "rest")
        self.assertEqual(rc, 0, doc)
        self.assertEqual(doc["steps"][0]["ci"]["state"], "no-checks")
        ship = self.invocations[0][0]
        self.assertIn("--head-sha", ship)
        self.assertEqual(ship[ship.index("--head-sha") + 1], "abc")
        self.assertIn("--branch", ship)
        self.assertEqual(ship[ship.index("--branch") + 1], "feat/rest-branch")

    def test_finish_end_to_end_ship_and_merge_see_matching_gates_sha(self):
        subprocess.run(["git", "init", "-q", self.dir], check=True)
        report = cli.runtime.CapabilityReport(
            tuple(
                cli.runtime.Capability(n, True, "ok", "test")
                for n in ("shell", "git", "worktree", "gh", "gh-auth")
            )
        )
        self.snapshots = [_ci("pass")]

        def invoke(argv, *, capture):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                cmd = [*argv, "--json"] if capture else argv
                code = cli.main(cmd)
            payload = None
            if capture:
                try:
                    payload = json.loads(out.getvalue())
                except Exception:
                    payload = out.getvalue()
            else:
                print(out.getvalue(), end="")
            return {"exit_code": code, "output": payload, "stderr": err.getvalue()}

        with (
            mock.patch("keel.cli._finish_invoke", side_effect=invoke),
            mock.patch("keel.cli.runtime.detect", return_value=report),
            mock.patch("keel.cli.github.ci_conclusion", return_value="SUCCESS"),
            mock.patch("keel.cli.github.ci_check_names", return_value=["build"]),
            mock.patch("keel.cli.github.pr_labels", return_value=None),
            mock.patch("keel.cli.github.pr_files", return_value=[]),
            mock.patch("keel.cli.github.pr_state", return_value="OPEN"),
            mock.patch("keel.cli.git.rev_parse", return_value="abc"),
            mock.patch(
                "keel.cli._merge_snapshot_over_best_transport",
                return_value=(
                    "gh-graphql",
                    {"ci": _ci("pass"), "head_sha": "abc", "merge_state": "CLEAN"},
                ),
            ),
            mock.patch(
                "keel.cli._verify_merge_evidence",
                return_value={
                    "head_sha": "abc",
                    "enforced": True,
                    "verification": {"status": "pass", "missing": []},
                },
            ),
            mock.patch("keel.cli.github.merge_pr", return_value=CommandResult(True, 0, "")),
        ):
            rc, doc, _ = self.finish("--approve-scope", "filesystem,git,github", "--operator", "t")
            self.assertEqual(rc, 0, doc)
            merge_step = next(s for s in doc["steps"] if s["name"] == "merge")
            self.assertEqual(merge_step["status"], "pass")
            merge_output = merge_step["output"]
            self.assertTrue(merge_output["gates_sha"]["matched"])
            self.assertEqual(merge_output["gates_sha"]["head_sha"], "abc")

            rc_human, out_human, _ = self.finish(
                "--approve-scope", "filesystem,git,github", "--operator", "t", json_out=False
            )
            self.assertEqual(rc_human, 0)
            self.assertIn("gates-sha: matched", out_human)

    def _real_ship_context(self, *, pr_labels=None, merge_pr_ok=True):
        subprocess.run(["git", "init", "-q", self.dir], check=True)
        report = cli.runtime.CapabilityReport(
            tuple(
                cli.runtime.Capability(n, True, "ok", "test")
                for n in ("shell", "git", "worktree", "gh", "gh-auth")
            )
        )
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch("keel.cli.runtime.detect", return_value=report))
        stack.enter_context(mock.patch("keel.cli.github.ci_conclusion", return_value="SUCCESS"))
        stack.enter_context(mock.patch("keel.cli.github.ci_check_names", return_value=["build"]))
        stack.enter_context(mock.patch("keel.cli.github.pr_labels", return_value=pr_labels))
        stack.enter_context(mock.patch("keel.cli.github.pr_files", return_value=[]))
        stack.enter_context(mock.patch("keel.cli.github.pr_state", return_value="OPEN"))
        if merge_pr_ok:
            stack.enter_context(
                mock.patch(
                    "keel.cli._verify_merge_evidence",
                    return_value={
                        "head_sha": "abc",
                        "enforced": True,
                        "verification": {"status": "pass", "missing": []},
                    },
                )
            )
            stack.enter_context(
                mock.patch("keel.cli.github.merge_pr", return_value=CommandResult(True, 0, ""))
            )
        return stack

    def test_finish_without_approve_scope_names_missing_scopes_and_flag(self):
        self.invoke_patch.stop()
        self.snapshots = [_ci("pass")]
        with self._real_ship_context(merge_pr_ok=False):
            rc, doc, _ = self.finish()
            rc_human, out_human, err_human = self.finish(json_out=False)

        self.assertEqual(rc, 1)
        self.assertEqual((doc["status"], doc["stopped_at"]), ("fail", "ship"))
        ship_step = next(s for s in doc["steps"] if s["name"] == "ship")
        for text in (ship_step["reason"], doc["reason"], ship_step["output"].get("error", "")):
            self.assertIn("filesystem", text)
            self.assertIn("git", text)
            self.assertIn("github", text)
            self.assertIn("--approve-scope", text)
        intake_block = ship_step["output"]["contract"]["issue_intake"]
        self.assertIs(intake_block.get("blocking"), False)
        self.assertEqual(intake_block.get("enforcement"), "non-blocking")

        self.assertEqual(rc_human, 1)
        self.assertIn("stopped at ship", out_human)
        reason_line = next(line for line in out_human.splitlines() if "reason :" in line)
        self.assertIn("filesystem", reason_line)
        self.assertIn("git", reason_line)
        self.assertIn("github", reason_line)
        self.assertIn("--approve-scope", reason_line)
        self.assertIn("--approve-scope", err_human)

    def test_finish_with_needs_input_intake_and_everything_else_valid_is_not_blocked(self):
        self.invoke_patch.stop()
        self.snapshots = [_ci("pass")]
        with (
            self._real_ship_context(),
            mock.patch("keel.cli.git.rev_parse", return_value="abc"),
        ):
            rc, doc, _ = self.finish("--approve-scope", "filesystem,git,github", "--operator", "t")
            rc_human, out_human, _ = self.finish(
                "--approve-scope", "filesystem,git,github", "--operator", "t", json_out=False
            )

        self.assertEqual(rc, 0, doc)
        ship_step = next(s for s in doc["steps"] if s["name"] == "ship")
        self.assertEqual(ship_step["status"], "pass")
        for location in (
            ship_step["output"]["contract"]["issue_intake"],
            ship_step["output"]["result"]["issue_intake"],
        ):
            self.assertEqual(location["status"], "needs-input")
            self.assertFalse(location["provided"])
            self.assertIs(location.get("blocking"), False)
            self.assertEqual(location.get("enforcement"), "non-blocking")

        self.assertEqual(rc_human, 0, out_human)
        self.assertIn("intake        : needs-input (informational, non-blocking)", out_human)

    def test_finish_missing_attribution_label_keeps_actionable_reason(self):
        self.invoke_patch.stop()
        self.snapshots = [_ci("pass")]
        with self._real_ship_context(pr_labels=["keel:ship"], merge_pr_ok=False):
            rc, doc, _ = self.finish("--approve-scope", "filesystem,git,github", "--operator", "t")
            rc_human, out_human, err_human = self.finish(
                "--approve-scope", "filesystem,git,github", "--operator", "t", json_out=False
            )

        expected_report = cli._attribution_report(
            cli.evidence.early_attribution_check(["keel:ship"], pr=7), pr=7
        )
        expected_reason = f"keel ship refused (exit 1): {expected_report}"
        self.assertEqual(rc, 1)
        self.assertEqual((doc["status"], doc["stopped_at"]), ("fail", "ship"))
        self.assertEqual([s["name"] for s in doc["steps"]], ["ci", "window", "ship"])
        ship_step = next(s for s in doc["steps"] if s["name"] == "ship")
        self.assertNotIn("result", ship_step["output"])
        self.assertEqual(ship_step["output"]["error"], expected_report)
        self.assertEqual(ship_step["reason"], expected_reason)
        self.assertEqual(doc["reason"], expected_reason)
        reason_line = next(line for line in out_human.splitlines() if "reason :" in line)
        self.assertEqual(reason_line.strip(), f"reason : {expected_reason}")
        self.assertIn(expected_report, err_human)
        for text in (ship_step["reason"], doc["reason"], reason_line):
            self.assertIn("PR #7 attribution:", text)
            self.assertIn("agent:<vendor>", text)
            self.assertIn("model:<base>", text)
            self.assertIn("gh pr edit 7", text)
        self.assertEqual(rc_human, 1)

    def test_finish_failing_gate_reason_beats_advisory_model_label_warning(self):
        self.invoke_patch.stop()
        self.config = self._write("")
        Path(self.config).write_text(
            "extends: keel\ncore_version: '^0.1'\nbase_branch: main\nrepo: tmp\n"
            "gates: [build]\nknobs:\n  build_gate_cmd: 'false'\n",
            encoding="utf-8",
        )
        self.snapshots = [_ci("pass")]
        with (
            self._real_ship_context(pr_labels=["keel:ship", "agent:claude"], merge_pr_ok=False),
            mock.patch("keel.cli.git.rev_parse", return_value="abc"),
        ):
            rc, doc, _ = self.finish("--approve-scope", "filesystem,git,github", "--operator", "t")
            rc_human, out_human, _ = self.finish(
                "--approve-scope", "filesystem,git,github", "--operator", "t", json_out=False
            )

        self.assertEqual(rc, 1)
        self.assertEqual((doc["status"], doc["stopped_at"]), ("fail", "ship"))
        ship_step = next(s for s in doc["steps"] if s["name"] == "ship")
        self.assertIn("blocking findings from gate(s): build", ship_step["reason"])
        self.assertNotIn("model:<base>", ship_step["reason"])
        self.assertEqual(rc_human, 1)
        reason_line = next(line for line in out_human.splitlines() if "reason :" in line)
        self.assertIn("blocking findings from gate(s): build", reason_line)
        self.assertNotIn("model:<base>", reason_line)

    @staticmethod
    def _git(cwd, *args):
        return subprocess.run(
            ["git", "-C", str(cwd), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def _init_pr_repo(self, root, *, file_count=8):
        self._git(root, "init", "-b", "main")
        self._git(root, "config", "user.email", "test@example.com")
        self._git(root, "config", "user.name", "Test User")
        self._git(root, "config", "commit.gpgsign", "false")
        (Path(root) / "README.md").write_text("base\n", encoding="utf-8")
        self._git(root, "add", "README.md")
        self._git(root, "commit", "-m", "base")
        main_sha = self._git(root, "rev-parse", "HEAD")

        self._git(root, "checkout", "-b", "feat/pr-work")
        src = Path(root) / "src"
        src.mkdir()
        expected = []
        for i in range(file_count):
            rel = f"src/f{i}.py"
            (Path(root) / rel).write_text(f"v = {i}\n", encoding="utf-8")
            expected.append(rel)
        self._git(root, "add", "src")
        self._git(root, "commit", "-m", "pr changes")
        pr_head = self._git(root, "rev-parse", "HEAD")

        self._git(root, "checkout", "-b", "other-branch", "main")
        (Path(root) / "other.txt").write_text("unrelated branch\n", encoding="utf-8")
        self._git(root, "add", "other.txt")
        self._git(root, "commit", "-m", "other branch work")
        other_sha = self._git(root, "rev-parse", "HEAD")
        return main_sha, pr_head, other_sha, expected

    def test_finish_from_another_branch_takes_changed_files_from_pr_head(self):
        self.invoke_patch.stop()
        main_sha, pr_head, _other_sha, expected = self._init_pr_repo(self.dir, file_count=8)
        # Switch checkout back to main (where diff main...HEAD is empty) and dirty the
        # working tree so neither HEAD nor the working tree matches the PR.
        self._git(self.dir, "checkout", "main")
        (Path(self.dir) / "README.md").write_text("dirty working tree\n", encoding="utf-8")

        def snap(_args):
            return (
                "gh-graphql",
                {
                    "ci": _ci("pass"),
                    "head_sha": pr_head,
                    "branch": "feat/pr-work",
                    "merge_state": "CLEAN",
                },
            )

        self.snapshot_patch.stop()
        with (
            self._real_ship_context(merge_pr_ok=False),
            mock.patch("keel.cli._merge_snapshot_over_best_transport", side_effect=snap),
            mock.patch(
                "keel.cli._verify_merge_evidence",
                return_value={
                    "head_sha": pr_head,
                    "enforced": True,
                    "verification": {"status": "pass", "missing": []},
                },
            ),
            mock.patch("keel.cli.github.merge_pr", return_value=CommandResult(True, 0, "")),
        ):
            rc, doc, _ = self.finish(
                "--head-sha",
                pr_head,
                "--approve-scope",
                "filesystem,git,github",
                "--operator",
                "t",
            )
            self.assertEqual(rc, 0, doc)
            ship_res = next(s for s in doc["steps"] if s["name"] == "ship")["output"]["result"]
            self.assertEqual(ship_res["changed_file_count"], 8)
            self.assertEqual(ship_res["changed_files"], expected)
            self.assertNotEqual(ship_res["changed_file_count"], 0)
            self.assertEqual(self._git(self.dir, "rev-parse", "HEAD"), main_sha)

            # Also when running from another feature branch without explicit --head-sha
            # (taking head_sha from the PR snapshot).
            self._git(self.dir, "checkout", "--", "README.md")
            self._git(self.dir, "checkout", "other-branch")
            rc2, doc2, _ = self.finish(
                "--approve-scope",
                "filesystem,git,github",
                "--operator",
                "t",
            )
            self.assertEqual(rc2, 0, doc2)
            ship_res2 = next(s for s in doc2["steps"] if s["name"] == "ship")["output"]["result"]
            self.assertEqual(ship_res2["changed_file_count"], 8)
            self.assertEqual(ship_res2["changed_files"], expected)
            self.assertNotIn("other.txt", ship_res2["changed_files"])

    def test_finish_fetches_missing_pr_head_and_base_from_origin(self):
        self.invoke_patch.stop()
        with tempfile.TemporaryDirectory() as remote_tmp:
            bare = Path(remote_tmp) / "origin.git"
            seed = Path(remote_tmp) / "seed"
            seed.mkdir()
            self._git(remote_tmp, "init", "--bare", str(bare))
            _main_sha, pr_head, _other_sha, expected = self._init_pr_repo(seed, file_count=8)
            self._git(seed, "remote", "add", "origin", str(bare))
            self._git(seed, "push", "origin", "main")

            # Clone before the PR commit exists on origin so checkout has no copy of it.
            checkout = Path(remote_tmp) / "checkout"
            self._git(remote_tmp, "clone", "--branch", "main", str(bare), str(checkout))
            self._git(seed, "push", "origin", "feat/pr-work:refs/pull/7/head")
            self.assertIsNone(cli.git.rev_parse(f"{pr_head}^{{commit}}", cwd=str(checkout)))
            config = Path(checkout) / "project.yaml"
            config.write_text(
                "extends: keel\ncore_version: '^0.1'\nbase_branch: main\nrepo: tmp\n"
                "gates: [build]\nknobs:\n  build_gate_cmd: 'true'\n",
                encoding="utf-8",
            )
            self.dir = str(checkout)
            self.config = str(config)

            def snap(_args):
                return (
                    "gh-graphql",
                    {
                        "ci": _ci("pass"),
                        "head_sha": pr_head,
                        "branch": "feat/pr-work",
                        "merge_state": "CLEAN",
                    },
                )

            self.snapshot_patch.stop()
            with (
                self._real_ship_context(merge_pr_ok=False),
                mock.patch("keel.cli._merge_snapshot_over_best_transport", side_effect=snap),
                mock.patch(
                    "keel.cli._verify_merge_evidence",
                    return_value={
                        "head_sha": pr_head,
                        "enforced": True,
                        "verification": {"status": "pass", "missing": []},
                    },
                ),
                mock.patch("keel.cli.github.merge_pr", return_value=CommandResult(True, 0, "")),
            ):
                rc, doc, _ = self.finish(
                    "--head-sha",
                    pr_head,
                    "--approve-scope",
                    "filesystem,git,github",
                    "--operator",
                    "t",
                )
            self.assertEqual(rc, 0, doc)
            ship_res = next(s for s in doc["steps"] if s["name"] == "ship")["output"]["result"]
            self.assertEqual(ship_res["changed_file_count"], 8)
            self.assertEqual(ship_res["changed_files"], expected)

    def test_finish_refuses_when_pr_head_cannot_be_fetched(self):
        self.invoke_patch.stop()
        main_sha, _pr_head, _other_sha, _expected = self._init_pr_repo(self.dir, file_count=8)
        self._git(self.dir, "checkout", "main")
        missing_sha = "f" * 40

        def snap(_args):
            return (
                "gh-graphql",
                {
                    "ci": _ci("pass"),
                    "head_sha": missing_sha,
                    "branch": "feat/missing",
                    "merge_state": "CLEAN",
                },
            )

        self.snapshot_patch.stop()
        with (
            self._real_ship_context(merge_pr_ok=False),
            mock.patch("keel.cli._merge_snapshot_over_best_transport", side_effect=snap),
        ):
            rc, doc, _ = self.finish(
                "--head-sha",
                missing_sha,
                "--approve-scope",
                "filesystem,git,github",
                "--operator",
                "t",
            )
            rc_human, out_human, err_human = self.finish(
                "--head-sha",
                missing_sha,
                "--approve-scope",
                "filesystem,git,github",
                "--operator",
                "t",
                json_out=False,
            )

        expected_msg = (
            f"checkout is at {main_sha}, PR head is {missing_sha}; "
            f"run from a worktree at {missing_sha}"
        )
        self.assertEqual(rc, 1, doc)
        self.assertEqual((doc["status"], doc["stopped_at"]), ("fail", "ship"))
        ship_step = next(s for s in doc["steps"] if s["name"] == "ship")
        self.assertNotIn("result", ship_step["output"])
        self.assertEqual(ship_step["output"]["error"], expected_msg)
        self.assertIn(expected_msg, doc["reason"])
        self.assertEqual(rc_human, 1)
        self.assertIn(expected_msg, out_human)
        self.assertIn(expected_msg, err_human)


class TestStepRefusalReason(unittest.TestCase):
    def test_prefers_structured_error_and_reason_over_stderr(self):
        self.assertEqual(
            finish.step_refusal_reason(
                "ship",
                {"exit_code": 1, "output": {"error": "missing consent"}, "stderr": "warning: x"},
            ),
            "keel ship refused (exit 1): missing consent",
        )
        self.assertEqual(
            finish.step_refusal_reason(
                "merge",
                {"exit_code": 1, "output": {"reason": "evidence gate failed"}, "stderr": "noise"},
            ),
            "keel merge refused (exit 1): evidence gate failed",
        )

    def test_extracts_missing_consent_from_contract_without_top_level_error(self):
        output = {
            "contract": {
                "operator_consent": {
                    "requires_operator_consent": True,
                    "missing_scope": ["filesystem", "git", "github"],
                }
            }
        }
        self.assertEqual(
            finish.step_refusal_reason("ship", {"exit_code": 1, "output": output}),
            "keel ship refused (exit 1): operator consent missing: filesystem, git, github "
            "(pass --approve-scope filesystem,git,github)",
        )

    def test_extracts_run_controls_halt_and_merge_block_reasons(self):
        halt_with_reason = {
            "result": {
                "run_ledger": {
                    "record": {
                        "run_controls": {
                            "hard_halt": True,
                            "reason": {"reason": "work unit budget exceeded"},
                        }
                    }
                }
            }
        }
        self.assertEqual(
            finish.step_refusal_reason("ship", {"exit_code": 1, "output": halt_with_reason}),
            "keel ship refused (exit 1): run controls halted: work unit budget exceeded",
        )
        halt_no_reason = {
            "result": {"run_ledger": {"record": {"run_controls": {"hard_halt": True}}}}
        }
        self.assertEqual(
            finish.step_refusal_reason("ship", {"exit_code": 1, "output": halt_no_reason}),
            "keel ship refused (exit 1): run controls halted",
        )
        block_output = {
            "contract": {"operator_consent": {"requires_operator_consent": False}},
            "result": {
                "run_ledger": {"record": {"run_controls": {"hard_halt": False}}},
                "assessment": {"merge": {"action": "block", "reason": "gate lint failed"}},
            },
        }
        self.assertEqual(
            finish.step_refusal_reason("ship", {"exit_code": 1, "output": block_output}),
            "keel ship refused (exit 1): gate lint failed",
        )

    def test_falls_back_to_stderr_and_bare_refusal_when_output_has_no_cause(self):
        empty_block = {"result": {"assessment": {"merge": {"action": "block", "reason": "  "}}}}
        self.assertEqual(
            finish.step_refusal_reason(
                "ship", {"exit_code": 1, "output": empty_block, "stderr": "a\nb\n\n"}
            ),
            "keel ship refused (exit 1): b",
        )
        non_block = {"result": {"assessment": {"merge": {"action": "merge", "reason": "ok"}}}}
        self.assertEqual(
            finish.step_refusal_reason("ship", {"exit_code": 1, "output": non_block}),
            "keel ship refused (exit 1)",
        )
        self.assertEqual(
            finish.step_refusal_reason("ship", {"exit_code": 1, "output": {"contract": "bad"}}),
            "keel ship refused (exit 1)",
        )
        self.assertEqual(
            finish.step_refusal_reason("ship", {"exit_code": 2, "output": "plain text"}),
            "keel ship refused (exit 2)",
        )


class TestFinishInvoke(unittest.TestCase):
    def test_a_refused_flag_is_the_steps_exit_code_not_an_escaped_systemexit(self):
        for raised, expected in ((SystemExit(2), 2), (SystemExit("usage"), 1)):
            with mock.patch("keel.cli.main", side_effect=raised):
                got = cli._finish_invoke(["merge", "p"], capture=True)
            self.assertEqual(got["exit_code"], expected)

    def test_every_step_argv_parses_with_json_appended(self):
        parser = cli.build_parser()
        for argv in TestArgvBuilders()._all().values():
            parser.parse_args([*argv, "--json"])

    def test_uncaptured_returns_only_the_exit_code(self):
        with mock.patch("keel.cli.main", return_value=3) as main:
            self.assertEqual(cli._finish_invoke(["merge", "p"], capture=False), {"exit_code": 3})
        main.assert_called_once_with(["merge", "p"])

    def test_uncaptured_tees_and_captures_non_empty_stderr(self):
        def fake(argv):
            print("operator consent required", file=sys.stderr)
            return 1

        err = io.StringIO()
        with mock.patch("keel.cli.main", side_effect=fake), contextlib.redirect_stderr(err):
            got = cli._finish_invoke(["ship", "p"], capture=False)
        self.assertEqual(got, {"exit_code": 1, "stderr": "operator consent required"})
        self.assertIn("operator consent required", err.getvalue())

    def test_uncaptured_catches_systemexit_and_writes_back_stderr(self):
        for raised, expected, msg in (
            (SystemExit(2), 2, "usage: keel merge: error: bad flag"),
            (SystemExit("usage"), 1, "usage error"),
        ):

            def fake(argv, _raised=raised, _msg=msg):
                print(_msg, file=sys.stderr)
                raise _raised

            err = io.StringIO()
            with mock.patch("keel.cli.main", side_effect=fake), contextlib.redirect_stderr(err):
                got = cli._finish_invoke(["merge", "p"], capture=False)
            self.assertEqual(got, {"exit_code": expected, "stderr": msg})
            self.assertIn(msg, err.getvalue())

    def test_uncaptured_writes_back_stderr_on_unexpected_exception(self):
        def fake(argv):
            print("partial diagnostic", file=sys.stderr)
            raise RuntimeError("boom")

        err = io.StringIO()
        with mock.patch("keel.cli.main", side_effect=fake), contextlib.redirect_stderr(err):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                cli._finish_invoke(["merge", "p"], capture=False)
        self.assertIn("partial diagnostic", err.getvalue())

    def test_captured_json_output_is_embedded_and_json_is_requested(self):
        def fake(argv):
            print(json.dumps({"status": "pass"}))
            print("note", file=sys.stderr)
            return 0

        with mock.patch("keel.cli.main", side_effect=fake) as main:
            got = cli._finish_invoke(["merge", "p"], capture=True)
        main.assert_called_once_with(["merge", "p", "--json"])
        self.assertEqual(got, {"exit_code": 0, "output": {"status": "pass"}, "stderr": "note"})

    def test_captured_text_output_is_kept_as_text(self):
        def fake(argv):
            print("plain text")
            return 1

        with mock.patch("keel.cli.main", side_effect=fake):
            got = cli._finish_invoke(["ship", "p"], capture=True)
        self.assertEqual(got, {"exit_code": 1, "output": "plain text"})

    def test_the_real_clock_and_sleep_are_the_monotonic_ones(self):
        with mock.patch("keel.cli.time.monotonic", return_value=5.0):
            self.assertEqual(cli._finish_clock(), 5.0)
        with mock.patch("keel.cli.time.sleep") as sleep:
            cli._finish_sleep(2)
        sleep.assert_called_once_with(2)


if __name__ == "__main__":
    unittest.main()
