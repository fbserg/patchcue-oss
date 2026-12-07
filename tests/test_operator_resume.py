from __future__ import annotations

import re
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import patchcue
from patchcue import (
    BLOCKED_LABEL,
    QUESTION_LABEL,
    REJECTED_LABEL,
    Configuration,
    GateApproval,
    Issue,
    OperatorConfiguration,
    RegisteredRepository,
    default_lock_path,
    find_worklog,
    main,
    override_rejected_issue,
    process_lock,
    start_gate_resume,
)
from tests.fakes import DEFAULT_OUTCOME_COMMENT, DEFAULT_PLAN_COMMENT, FakeBoundary, operator_override_rejection, operator_resume_question, run_once

QUESTION_PLAN = DEFAULT_PLAN_COMMENT + "\nQUESTION: Which account owns the deployment?"
QUESTION_OUTCOME = """<!-- patchcue:outcome v=1 issue=7 -->
OUTCOME: question
QUESTION: Which region should receive the change?
EVIDENCE: The issue does not name a region."""
SUPERSEDED_OUTCOME = """<!-- patchcue:outcome v=1 issue=7 -->
OUTCOME: superseded"""


class OperatorResumeTests(unittest.TestCase):
    def configuration(self, *, auto_approve_gates: bool = False) -> Configuration:
        return Configuration(
            "synthetic/repository",
            frozenset({"controller-user"}),
            "patchcue:ready",
            ("worker",),
            auto_approve_gates=auto_approve_gates,
        )

    def operator(self, config: Configuration | None = None) -> OperatorConfiguration:
        root = Path(tempfile.mkdtemp())
        runtime = root / "runtime"
        runtime.mkdir()
        return OperatorConfiguration(
            (RegisteredRepository(root / "checkout", config or self.configuration(), 0),),
            runtime,
            60,
        )

    def test_same_account_operator_resumes_each_explicit_question_and_records_action(
        self,
    ) -> None:
        fake = FakeBoundary(
            author="controller-user",
            plan_comment=QUESTION_PLAN,
            outcome_comment=None,
            draft_pr=False,
        )
        self.assertEqual(run_once(self.configuration(), fake), 0)
        self.assertEqual(fake.labels, {QUESTION_LABEL})
        fake.plan_comment = None
        fake.outcome_comment = QUESTION_OUTCOME

        self.assertEqual(
            operator_resume_question(self.operator(), "synthetic/repository", 7, fake),
            0,
        )

        self.assertEqual(len(fake.worker_calls), 2)
        self.assertIn("recovery invocation", fake.worker_calls[1][-1])
        self.assertIn("- Attempt: 2", fake.worklog)
        self.assertIn("- State: question", fake.worklog)
        self.assertIn("Question resume authorized by controller-user at ", fake.worklog)
        self.assertIn("Worker outcome asks a question.", fake.worklog)
        fake.outcome_comment = SUPERSEDED_OUTCOME
        self.assertEqual(
            operator_resume_question(self.operator(), "synthetic/repository", 7, fake),
            0,
        )
        self.assertEqual(len(fake.worker_calls), 3)
        self.assertIn("- State: superseded", fake.worklog)

    def test_resumed_question_reaches_review_and_lands_once_even_after_restart(self) -> None:
        config = replace(self.configuration(), gate_surfaces=("file",), land_command=("land-cmd",))
        for interruption in (None, "persist_worker_exit", "publish_state"):
            with self.subTest(interruption=interruption):
                fake = FakeBoundary(
                    author="controller-user", plan_comment=QUESTION_PLAN,
                    outcome_comment=QUESTION_OUTCOME, draft_pr=False,
                )
                self.assertEqual(run_once(config, fake), 0)
                self.assertIn("- State: question", fake.worklog)
                fake.add_issue_comment("Use the office account.", author="controller-user")
                fake.plan_comment = None
                fake.outcome_comment = DEFAULT_OUTCOME_COMMENT
                fake.draft_pr = True
                fake.land_results.append(fake.completed(("land-cmd",), stdout="landed"))
                if interruption:
                    with patch(f"patchcue.{interruption}", side_effect=InterruptedError):
                        with self.assertRaises(InterruptedError):
                            operator_resume_question(self.operator(config), config.repository, 7, fake)
                else:
                    self.assertEqual(operator_resume_question(self.operator(config), config.repository, 7, fake), 0)
                self.assertEqual(run_once(config, fake), 0)
                self.assertEqual(len(fake.worker_calls), 2)
                self.assertEqual(len(fake.reviewer_calls), 1)
                self.assertEqual(len(fake.land_calls), 1)
                self.assertIn("- State: landed", fake.worklog)

    def test_resume_cannot_reuse_a_pr_outcome_that_predates_the_answer(self) -> None:
        config = self.configuration()
        fake = FakeBoundary(author="controller-user", plan_comment=QUESTION_PLAN)
        self.assertEqual(run_once(config, fake), 0)
        self.assertIn("- State: question", fake.worklog)
        fake.plan_comment = fake.outcome_comment = None
        self.assertEqual(operator_resume_question(self.operator(config), config.repository, 7, fake), 1)
        self.assertIn("Question resume produced no new plan or outcome.", fake.worklog)
        self.assertFalse(fake.reviewer_calls)

    def test_new_plan_question_after_resume_still_parks(self) -> None:
        config = self.configuration()
        fake = FakeBoundary(author="controller-user", plan_comment=QUESTION_PLAN, outcome_comment=None)
        self.assertEqual(run_once(config, fake), 0)
        fake.plan_comment = DEFAULT_PLAN_COMMENT + "\nQUESTION: Which site is affected?"
        fake.outcome_comment = DEFAULT_OUTCOME_COMMENT
        self.assertEqual(operator_resume_question(self.operator(config), config.repository, 7, fake), 0)
        self.assertIn("- State: question", fake.worklog)
        self.assertFalse(fake.reviewer_calls)

    def test_same_account_operator_overrides_rejection_at_current_head(self) -> None:
        fake = FakeBoundary(
            author="controller-user",
            reviewer_output="VERDICT: reject\nFINDINGS:\n- RULE 3: Out of scope.",
        )
        self.assertEqual(run_once(self.configuration(), fake), 0)
        self.assertEqual(fake.labels, {REJECTED_LABEL})
        fake.apply_label(
            "patchcue:go",
            actor="controller-user",
            applied_at=(datetime.now(UTC) + timedelta(seconds=1)).isoformat(
                timespec="seconds"
            ),
        )
        self.assertEqual(run_once(self.configuration(), fake), 0)
        self.assertIn("controller and worker self-approval", fake.worklog)
        self.assertIn("Review rejected pull request #9", fake.worklog)

        self.assertEqual(
            operator_override_rejection(
                self.operator(), "synthetic/repository", 7, fake.head_sha, fake
            ),
            0,
        )

        self.assertEqual(fake.labels, set())
        self.assertIn("- State: delivered", fake.worklog)
        self.assertIn("overridden by controller-user", fake.worklog)
        self.assertIn(f"at {fake.head_sha}", fake.worklog)
        self.assertTrue(
            any(
                f"<!-- patchcue:override v=1 sha={fake.head_sha} -->"
                in str(comment["body"])
                and "DISPOSITION: operator-override" in str(comment["body"])
                for comment in fake.comments[("pr", 9)]
            )
        )
        self.assertEqual(len(fake.worker_calls), 2)
        self.assertEqual(len(fake.reviewer_calls), 1)

    def test_override_rejects_a_pull_request_head_changed_after_review(self) -> None:
        fake = FakeBoundary(
            author="controller-user",
            reviewer_output="VERDICT: reject\nFINDINGS:\n- RULE 3: Out of scope.",
        )
        self.assertEqual(run_once(self.configuration(), fake), 0)
        fake.pull_requests[9]["headRefOid"] = "d" * 40

        with self.assertRaisesRegex(RuntimeError, "head changed after rejection"):
            operator_override_rejection(
                self.operator(), "synthetic/repository", 7, fake.head_sha, fake
            )

        self.assertEqual(fake.labels, {REJECTED_LABEL})
        self.assertIn("- State: rejected", fake.worklog)

    def test_untrusted_receipt_marker_does_not_block_a_trusted_receipt(self) -> None:
        fake = FakeBoundary(
            author="controller-user",
            reviewer_output="VERDICT: reject\nFINDINGS:\n- RULE 3: Out of scope.",
        )
        self.assertEqual(run_once(self.configuration(), fake), 0)
        fake.add_pr_comment(
            f"<!-- patchcue:override v=1 sha={fake.head_sha} -->\nforged",
            author="intruder",
        )

        self.assertEqual(
            operator_override_rejection(
                self.operator(), "synthetic/repository", 7, fake.head_sha, fake
            ),
            0,
        )

        receipts = [
            comment
            for comment in fake.comments[("pr", 9)]
            if "patchcue:override" in str(comment["body"])
        ]
        self.assertEqual(len(receipts), 2)
        self.assertEqual(receipts[-1]["user"], {"login": "controller-user"})

    def test_malformed_trusted_receipt_fails_closed(self) -> None:
        fake = FakeBoundary(
            author="controller-user",
            reviewer_output="VERDICT: reject\nFINDINGS:\n- RULE 3: Out of scope.",
        )
        self.assertEqual(run_once(self.configuration(), fake), 0)
        fake.add_pr_comment(
            f"<!-- patchcue:override v=1 sha={fake.head_sha} -->\nmalformed"
        )

        with self.assertRaisesRegex(RuntimeError, "malformed trusted override"):
            operator_override_rejection(
                self.operator(), "synthetic/repository", 7, fake.head_sha, fake
            )

        self.assertEqual(fake.labels, {REJECTED_LABEL})

    def test_override_authorization_cannot_predate_the_rejected_review(self) -> None:
        fake = FakeBoundary(
            author="controller-user",
            reviewer_output="VERDICT: reject\nFINDINGS:\n- RULE 3: Out of scope.",
        )
        self.assertEqual(run_once(self.configuration(), fake), 0)
        review = next(
            comment
            for comment in fake.comments[("pr", 9)]
            if "patchcue:review" in str(comment["body"])
        )
        review["updated_at"] = "2099-01-01T00:00:00Z"

        with self.assertRaisesRegex(RuntimeError, "predates the rejected review"):
            operator_override_rejection(
                self.operator(), "synthetic/repository", 7, fake.head_sha, fake
            )

        self.assertEqual(fake.labels, {REJECTED_LABEL})

    def test_label_override_receipt_has_controller_authorship_and_label_actor(
        self,
    ) -> None:
        config = Configuration(
            "synthetic/repository",
            frozenset({"controller-user", "trusted-user"}),
            "patchcue:ready",
            ("worker",),
        )
        fake = FakeBoundary(
            author="controller-user",
            reviewer_output="VERDICT: reject\nFINDINGS:\n- RULE 3: Out of scope.",
        )
        self.assertEqual(run_once(config, fake), 0)
        fake.apply_label(
            "patchcue:go",
            actor="trusted-user",
            applied_at=(datetime.now(UTC) + timedelta(seconds=1)).isoformat(
                timespec="seconds"
            ),
        )

        self.assertEqual(run_once(config, fake), 0)

        receipt = next(
            comment
            for comment in fake.comments[("pr", 9)]
            if "patchcue:override" in str(comment["body"])
        )
        self.assertEqual(receipt["user"], {"login": "controller-user"})
        self.assertIn("ACTOR: trusted-user", str(receipt["body"]))

    def test_rejected_worklog_without_a_rejection_record_blocks_only_that_issue(self) -> None:
        config = Configuration(
            "synthetic/repository",
            frozenset({"controller-user", "trusted-user"}),
            "patchcue:ready",
            ("worker",),
        )
        fake = FakeBoundary(
            author="controller-user",
            reviewer_output="VERDICT: reject\nFINDINGS:\n- RULE 3: Out of scope.",
        )
        self.assertEqual(run_once(config, fake), 0)
        comment = next(c for c in fake.comments[("issue", 7)] if "- Rejection: " in str(c["body"]))
        comment["body"] = re.sub(r"- Rejection: .*", "- Rejection: none", str(comment["body"]))
        fake.apply_label(
            "patchcue:go",
            actor="trusted-user",
            applied_at=(datetime.now(UTC) + timedelta(seconds=1)).isoformat(timespec="seconds"),
        )

        run_once(config, fake)

        self.assertIn("- State: blocked", fake.worklog)
        self.assertIn("no recognized rejection record", fake.worklog)
        self.assertIn(BLOCKED_LABEL, fake.labels)
        self.assertNotIn(REJECTED_LABEL, fake.labels)
        self.assertNotIn("patchcue:go", fake.labels)
        run_once(config, fake)

    def test_crash_after_receipt_reuses_one_durable_receipt(self) -> None:
        fake = FakeBoundary(
            author="controller-user",
            reviewer_output="VERDICT: reject\nFINDINGS:\n- RULE 3: Out of scope.",
        )
        config = self.configuration()
        self.assertEqual(run_once(config, fake), 0)
        worklog = find_worklog(config, 7, fake)
        assert worklog is not None
        issue = Issue(
            7,
            "controller-user",
            "2026-01-01T00:00:00Z",
            frozenset(fake.labels),
        )

        def crash(checkpoint: str) -> None:
            if checkpoint == "override-receipt-publication":
                raise RuntimeError("synthetic controller death")

        with self.assertRaisesRegex(RuntimeError, "synthetic controller death"):
            override_rejected_issue(
                config,
                issue,
                worklog,
                "controller-user",
                "2026-09-16T00:00:00Z",
                fake.head_sha,
                fake,
                crash,
            )

        self.assertEqual(
            override_rejected_issue(
                config,
                issue,
                worklog,
                "controller-user",
                "2026-09-16T00:00:01Z",
                fake.head_sha,
                fake,
            ).exit_code,
            0,
        )
        self.assertEqual(
            sum(
                "patchcue:override" in str(comment["body"])
                for comment in fake.comments[("pr", 9)]
            ),
            1,
        )

    def test_rejected_review_after_gate_authorization_can_be_overridden(self) -> None:
        required_plan = DEFAULT_PLAN_COMMENT.replace("GATE: none", "GATE: required")
        fake = FakeBoundary(
            author="controller-user",
            plan_comment=required_plan,
            outcome_comment=None,
            draft_pr=False,
            reviewer_output="VERDICT: reject\nFINDINGS:\n- RULE 3: Out of scope.",
        )
        config = self.configuration(auto_approve_gates=True)
        self.assertEqual(run_once(config, fake), 0)
        fake.plan_comment = None
        fake.outcome_comment = DEFAULT_OUTCOME_COMMENT
        fake.draft_pr = True
        self.assertEqual(run_once(config, fake), 0)
        self.assertIn("Gate approved by repository-policy", fake.worklog)

        self.assertEqual(
            operator_override_rejection(
                self.operator(), "synthetic/repository", 7, fake.head_sha, fake
            ),
            0,
        )
        self.assertIn("- State: delivered", fake.worklog)

    def test_question_after_gate_attempt_can_resume_again_for_a_new_question(
        self,
    ) -> None:
        required_plan = DEFAULT_PLAN_COMMENT.replace("GATE: none", "GATE: required")
        fake = FakeBoundary(
            author="controller-user",
            plan_comment=required_plan,
            outcome_comment=None,
            draft_pr=False,
        )
        config = self.configuration(auto_approve_gates=True)
        self.assertEqual(run_once(config, fake), 0)
        fake.plan_comment = QUESTION_PLAN
        self.assertEqual(run_once(config, fake), 0)
        self.assertIn("- Attempt: 2", fake.worklog)
        self.assertIn("- State: question", fake.worklog)
        fake.plan_comment = None
        fake.outcome_comment = QUESTION_OUTCOME

        self.assertEqual(
            operator_resume_question(self.operator(), "synthetic/repository", 7, fake),
            0,
        )

        self.assertIn("- Attempt: 3", fake.worklog)
        fake.plan_comment = DEFAULT_PLAN_COMMENT
        fake.outcome_comment = SUPERSEDED_OUTCOME
        self.assertEqual(
            operator_resume_question(self.operator(), "synthetic/repository", 7, fake),
            0,
        )
        self.assertIn("- Attempt: 4", fake.worklog)
        self.assertIn("- State: superseded", fake.worklog)

    def test_repository_lock_blocks_both_operator_actions_before_reads(self) -> None:
        fake = FakeBoundary(
            author="controller-user",
            plan_comment=QUESTION_PLAN,
            outcome_comment=None,
            draft_pr=False,
        )
        self.assertEqual(run_once(self.configuration(), fake), 0)
        operator = self.operator()
        lock = default_lock_path(operator.repositories[0].configuration)

        with process_lock(lock) as acquired:
            self.assertTrue(acquired)
            with self.assertRaisesRegex(RuntimeError, "repository .* is active"):
                operator_resume_question(operator, "synthetic/repository", 7, fake)
            with self.assertRaisesRegex(RuntimeError, "repository .* is active"):
                operator_override_rejection(
                    operator,
                    "synthetic/repository",
                    7,
                    fake.head_sha,
                    fake,
                )

        self.assertEqual(len(fake.worker_calls), 1)

    def test_restart_after_question_authorization_invokes_the_worker_once(self) -> None:
        fake = FakeBoundary(
            author="controller-user",
            plan_comment=QUESTION_PLAN,
            outcome_comment=None,
            draft_pr=False,
        )
        config = self.configuration()
        self.assertEqual(run_once(config, fake), 0)
        worklog = find_worklog(config, 7, fake)
        assert worklog is not None
        issue = Issue(
            7,
            "controller-user",
            "2026-01-01T00:00:00Z",
            frozenset(fake.labels),
        )
        start_gate_resume(
            config,
            issue,
            worklog,
            GateApproval("controller-user", "2026-09-16T00:00:00Z"),
            fake,
            "Question resume authorized",
        )
        fake.plan_comment = None
        fake.outcome_comment = QUESTION_OUTCOME

        self.assertEqual(run_once(config, fake), 0)

        self.assertEqual(len(fake.worker_calls), 2)
        self.assertIn("recovery invocation", fake.worker_calls[1][-1])
        self.assertIn("- Attempt: 2", fake.worklog)

    def test_real_operator_resume_uses_the_subprocess_reviewer_adapter(self) -> None:
        fake = FakeBoundary(
            author="controller-user",
            plan_comment=QUESTION_PLAN,
            outcome_comment=None,
            draft_pr=False,
        )
        self.assertEqual(run_once(self.configuration(), fake), 0)
        fake.plan_comment = DEFAULT_PLAN_COMMENT
        fake.outcome_comment = DEFAULT_OUTCOME_COMMENT
        fake.draft_pr = True
        with (
            patch("patchcue.repository_runner", return_value=fake),
            patch(
                "patchcue.subprocess.run",
                side_effect=lambda argv, **kwargs: fake.run_reviewer(
                    argv, kwargs["input"], kwargs["cwd"], kwargs["timeout"]
                ),
            ) as reviewer,
        ):
            self.assertEqual(
                patchcue.operator_resume_question(
                    self.operator(), "synthetic/repository", 7
                ),
                0,
            )

        self.assertEqual(reviewer.call_count, 1)
        self.assertIn("- State: delivered", fake.worklog)

    def test_operator_actions_require_a_registered_repository_and_trusted_issue(
        self,
    ) -> None:
        fake = FakeBoundary(author="intruder", plan_comment=QUESTION_PLAN)
        with self.assertRaisesRegex(RuntimeError, "is not an allowed author"):
            operator_resume_question(self.operator(), "synthetic/repository", 7, fake)
        with self.assertRaisesRegex(RuntimeError, "not registered"):
            operator_resume_question(self.operator(), "other/repository", 7, fake)

    def test_cli_routes_explicit_operator_actions(self) -> None:
        operator = self.operator()
        with (
            patch("patchcue.configuration_from_toml", return_value=operator),
            patch("patchcue.operator_resume_question", return_value=0) as resume,
        ):
            self.assertEqual(
                main(
                    [
                        "resume-question",
                        "--config",
                        "/tmp/operator.toml",
                        "--repository",
                        "synthetic/repository",
                        "--issue",
                        "7",
                    ]
                ),
                0,
            )
        resume.assert_called_once_with(operator, "synthetic/repository", 7)

        with (
            patch("patchcue.configuration_from_toml", return_value=operator),
            patch("patchcue.operator_override_rejection", return_value=0) as override,
        ):
            self.assertEqual(
                main(
                    [
                        "override-rejection",
                        "--config",
                        "/tmp/operator.toml",
                        "--repository",
                        "synthetic/repository",
                        "--issue",
                        "7",
                        "--expected-head",
                        "c" * 40,
                    ]
                ),
                0,
            )
        override.assert_called_once_with(operator, "synthetic/repository", 7, "c" * 40)

    def test_allowed_author_go_overrides_a_rejected_plan_by_resuming_the_worker(
        self,
    ) -> None:
        config = Configuration(
            "synthetic/repository",
            frozenset({"controller-user", "trusted-user"}),
            "patchcue:ready",
            ("worker",),
        )
        required_plan = DEFAULT_PLAN_COMMENT.replace("GATE: none", "GATE: required")
        fake = FakeBoundary(
            author="controller-user",
            plan_comment=required_plan,
            outcome_comment=None,
            draft_pr=False,
            plan_reviewer_output="VERDICT: reject\nFINDINGS:\n- RULE 2: No test named.",
        )
        self.assertEqual(run_once(config, fake), 0)
        fake.apply_label(
            "patchcue:go",
            actor="trusted-user",
            applied_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        self.assertEqual(run_once(config, fake), 0)
        # First rejection granted one rework; the reworked plan parks again.
        fake.apply_label(
            "patchcue:go",
            actor="trusted-user",
            applied_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        self.assertEqual(run_once(config, fake), 0)
        self.assertEqual(fake.labels, {REJECTED_LABEL})
        self.assertIn("Plan review rejected the plan for issue #7", fake.worklog)
        self.assertEqual(len(fake.worker_calls), 2)

        fake.plan_reviewer_output = "VERDICT: proceed\nFINDINGS:\n- None."
        fake.outcome_comment = SUPERSEDED_OUTCOME
        fake.apply_label(
            "patchcue:go",
            actor="trusted-user",
            applied_at=(datetime.now(UTC) + timedelta(seconds=1)).isoformat(
                timespec="seconds"
            ),
        )

        self.assertEqual(run_once(config, fake), 0)

        self.assertEqual(len(fake.worker_calls), 3)
        self.assertIn("recovery invocation", fake.worker_calls[1][-1])
        self.assertEqual(len(fake.plan_reviewer_calls), 2)
        self.assertIn("- State: superseded", fake.worklog)
        self.assertIn("Plan review rejection overridden by trusted-user", fake.worklog)

    def test_operator_override_rejection_resumes_a_rejected_plan_at_the_matching_comment(
        self,
    ) -> None:
        required_plan = DEFAULT_PLAN_COMMENT.replace("GATE: none", "GATE: required")
        fake = FakeBoundary(
            author="controller-user",
            plan_comment=required_plan,
            outcome_comment=None,
            draft_pr=False,
            plan_reviewer_output="VERDICT: reject\nFINDINGS:\n- RULE 2: No test named.",
        )
        config = self.configuration(auto_approve_gates=True)
        self.assertEqual(run_once(config, fake), 0)
        self.assertEqual(run_once(config, fake), 0)  # first rejection: one rework
        self.assertEqual(run_once(config, fake), 0)  # second rejection: parked
        self.assertEqual(fake.labels, {REJECTED_LABEL})
        rejected_plan_comment_id = [
            comment["id"]
            for comment in fake.comments[("issue", 7)]
            if str(comment["body"]).startswith("<!-- patchcue:plan v=1")
        ][-1]

        fake.plan_reviewer_output = "VERDICT: proceed\nFINDINGS:\n- None."
        fake.outcome_comment = SUPERSEDED_OUTCOME

        self.assertEqual(
            operator_override_rejection(
                self.operator(),
                "synthetic/repository",
                7,
                str(rejected_plan_comment_id),
                fake,
            ),
            0,
        )

        self.assertEqual(len(fake.worker_calls), 3)
        self.assertIn("- State: superseded", fake.worklog)
        self.assertIn("Plan review rejection overridden by controller-user", fake.worklog)

    def test_operator_override_rejection_rejects_a_mismatched_plan_reference(
        self,
    ) -> None:
        required_plan = DEFAULT_PLAN_COMMENT.replace("GATE: none", "GATE: required")
        fake = FakeBoundary(
            author="controller-user",
            plan_comment=required_plan,
            outcome_comment=None,
            draft_pr=False,
            plan_reviewer_output="VERDICT: reject\nFINDINGS:\n- RULE 2: No test named.",
        )
        config = self.configuration(auto_approve_gates=True)
        self.assertEqual(run_once(config, fake), 0)
        self.assertEqual(run_once(config, fake), 0)  # first rejection: one rework
        self.assertEqual(run_once(config, fake), 0)  # second rejection: parked
        self.assertEqual(fake.labels, {REJECTED_LABEL})

        with self.assertRaisesRegex(
            RuntimeError, "does not match the rejected plan comment"
        ):
            operator_override_rejection(
                self.operator(), "synthetic/repository", 7, "999999", fake
            )

    def test_crash_after_plan_override_persistence_is_recovered_by_reconciliation(
        self,
    ) -> None:
        required_plan = DEFAULT_PLAN_COMMENT.replace("GATE: none", "GATE: required")
        fake = FakeBoundary(
            author="controller-user",
            plan_comment=required_plan,
            outcome_comment=None,
            draft_pr=False,
            plan_reviewer_output="VERDICT: reject\nFINDINGS:\n- RULE 2: No test named.",
        )
        config = self.configuration(auto_approve_gates=True)
        self.assertEqual(run_once(config, fake), 0)
        self.assertEqual(run_once(config, fake), 0)  # first rejection: one rework
        self.assertEqual(run_once(config, fake), 0)  # second rejection: parked
        self.assertEqual(fake.labels, {REJECTED_LABEL})
        worklog = find_worklog(config, 7, fake)
        assert worklog is not None
        issue = Issue(7, "controller-user", "2026-01-01T00:00:00Z", frozenset(fake.labels))
        # Simulate the controller dying right after `override_rejected_plan`
        # persists the resumed worklog but before it invokes the worker.
        start_gate_resume(
            config,
            issue,
            worklog,
            GateApproval("controller-user", "2026-09-16T00:00:00Z"),
            fake,
            "Plan review rejection overridden",
        )
        fake.plan_comment = None
        fake.outcome_comment = SUPERSEDED_OUTCOME

        self.assertEqual(run_once(config, fake), 0)

        self.assertEqual(len(fake.worker_calls), 3)
        self.assertIn("recovery invocation", fake.worker_calls[1][-1])
        self.assertIn("- State: superseded", fake.worklog)


if __name__ == "__main__":
    unittest.main()
