from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from patchcue import (
    AWAITING_GO_LABEL,
    BLOCKED_LABEL,
    QUESTION_LABEL,
    READY_LABEL,
    RUNNING_LABEL,
    Configuration,
    OperatorConfiguration,
    RegisteredRepository,
    find_worklog,
)
from tests.fakes import (
    DEFAULT_PLAN_COMMENT,
    FakeBoundary,
    run_all,
    run_once,
)


class LifecycleTests(unittest.TestCase):
    """Black-box proofs over the GitHub, Git, Codex, scheduler, and crash seams."""

    def operator(self, root: Path) -> OperatorConfiguration:
        runtime = root / "runtime"
        checkout = root / "checkout"
        runtime.mkdir()
        checkout.mkdir()
        (checkout / ".git").mkdir()
        (checkout / "AGENTS.md").write_text("synthetic worker workflow")
        repository = RegisteredRepository(
            checkout,
            Configuration(
                "synthetic/repository",
                frozenset({"trusted-user"}),
                READY_LABEL,
                ("codex", "exec", "--full-auto"),
            ),
            0,
        )
        return OperatorConfiguration((repository,), runtime, 60)

    def test_trusted_issue_reaches_one_verified_draft_pr(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            fake = FakeBoundary()

            self.assertEqual(run_all(self.operator(Path(temporary)), fake), 0)

        self.assertEqual(len(fake.worker_calls), 1)
        self.assertEqual(fake.created_branches, ["patchcue/7"])
        self.assertEqual(fake.created_pull_requests, ["urn:patchcue:pull:9"])
        self.assertTrue(
            any(call[:3] == ("gh", "pr", "view") for call in fake.calls),
            "the controller must hydrate GitHub's incomplete issue closing reference",
        )
        self.assertIn("- State: delivered", fake.worklog)
        self.assertEqual(len(fake.reviewer_calls), 1)
        self.assertIn("- Verified artifact: urn:patchcue:pull:9", fake.worklog)
        self.assertNotIn(READY_LABEL, fake.labels)
        self.assertNotIn(RUNNING_LABEL, fake.labels)
        self.assertNotIn(BLOCKED_LABEL, fake.labels)

    def test_interrupted_first_attempt_resumes_once_then_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            config = self.operator(Path(temporary))
            fake = FakeBoundary(worker_exit=17, draft_pr=False, outcome_comment=None)

            def crash_at_worker_start(checkpoint: str) -> None:
                if checkpoint == "worker-start":
                    raise RuntimeError("synthetic process interruption")

            # The scheduler/controller process dies after durable claim, before Codex.
            import patchcue

            original = patchcue.run_once_detailed

            def interrupted(*args: object, **kwargs: object):
                return original(*args, checkpoint=crash_at_worker_start, **kwargs)

            patchcue.run_once_detailed = interrupted
            try:
                with self.assertRaisesRegex(
                    RuntimeError, "synthetic process interruption"
                ):
                    run_all(config, fake)
            finally:
                patchcue.run_once_detailed = original

            self.assertEqual(run_all(config, fake), 0)

        self.assertEqual(len(fake.worker_calls), 1)
        self.assertEqual(fake.worker_calls[0][:3], ("codex", "exec", "--full-auto"))
        self.assertIn("recovery invocation", fake.worker_calls[0][-1])
        self.assertNotIn(" resume ", fake.worker_calls[0][-1])
        self.assertIn("- Attempt: 2", fake.worklog)
        fake.assert_blocked()

    def test_untrusted_issue_is_inert_across_scheduler_passes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            fake = FakeBoundary(author="untrusted-user")
            config = self.operator(Path(temporary))

            self.assertEqual(run_all(config, fake), 0)
            self.assertEqual(run_all(config, fake), 0)

        self.assertTrue(
            all(call[:3] == ("gh", "label", "create") for call in fake.mutations)
        )
        self.assertEqual(fake.worker_calls, [])
        self.assertEqual(fake.created_branches, [])
        self.assertEqual(fake.created_pull_requests, [])

    def test_repeated_scheduler_passes_do_not_duplicate_durable_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            fake = FakeBoundary()
            config = self.operator(Path(temporary))

            self.assertEqual(run_all(config, fake), 0)
            self.assertEqual(run_all(config, fake), 0)
            self.assertEqual(run_all(config, fake), 0)

        self.assertEqual(len(fake.worker_calls), 1)
        self.assertEqual(fake.worklog.count("<!-- patchcue:run v=2 issue=7 -->"), 1)
        self.assertEqual(fake.created_branches, ["patchcue/7"])
        self.assertEqual(fake.created_pull_requests, ["urn:patchcue:pull:9"])

    def test_deleted_runtime_files_do_not_change_github_reconciliation(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            config = self.operator(Path(temporary))
            fake = FakeBoundary()

            def crash_after_claim(checkpoint: str) -> None:
                if checkpoint == "label-claim":
                    raise RuntimeError("synthetic process interruption")

            import patchcue

            original = patchcue.run_once_detailed

            def interrupted(*args: object, **kwargs: object):
                return original(*args, checkpoint=crash_after_claim, **kwargs)

            patchcue.run_once_detailed = interrupted
            try:
                with self.assertRaisesRegex(
                    RuntimeError, "synthetic process interruption"
                ):
                    run_all(config, fake)
            finally:
                patchcue.run_once_detailed = original

            shutil.rmtree(config.runtime_directory)
            config.runtime_directory.mkdir()
            self.assertEqual(run_all(config, fake), 0)

        self.assertEqual(len(fake.worker_calls), 1)
        self.assertEqual(fake.created_pull_requests, ["urn:patchcue:pull:9"])
        self.assertIn("- Attempt: 2", fake.worklog)
        self.assertIn("- State: delivered", fake.worklog)

    def test_superseded_outcome_wins_before_closed_pull_request_probe(self) -> None:
        outcome = """<!-- patchcue:outcome v=1 issue=7 -->
OUTCOME: superseded"""
        fake = FakeBoundary(
            outcome_comment=outcome,
            pull_request_state="CLOSED",
        )

        self.assertEqual(run_once(self.operator_configuration(), fake), 0)
        self.assertIn("- State: superseded", fake.worklog)
        self.assertEqual(fake.labels, set())
        self.assertEqual(fake.closing_reference_lookups, 0)
        self.assertTrue(
            any(
                "<!-- patchcue:outcome v=1 issue=7 -->" in str(comment["body"])
                for comment in fake.comments[("pr", 9)]
            )
        )

        self.assertEqual(run_once(self.operator_configuration(), fake), 0)
        self.assertEqual(len(fake.worker_calls), 1)

    def operator_configuration(self) -> Configuration:
        return Configuration(
            "synthetic/repository",
            frozenset({"trusted-user"}),
            READY_LABEL,
            ("worker",),
        )

    def test_missing_or_unknown_plan_protocol_blocks(self) -> None:
        for plan in (
            None,
            DEFAULT_PLAN_COMMENT.replace("PROTOCOL: v1", "PROTOCOL: v9"),
        ):
            with self.subTest(plan=plan):
                fake = FakeBoundary(plan_comment=plan, draft_pr=False)
                self.assertEqual(run_once(self.operator_configuration(), fake), 1)
                fake.assert_blocked()

    def test_nonzero_gate_plan_without_outcome_blocks(self) -> None:
        required_gate_plan = DEFAULT_PLAN_COMMENT.replace(
            "GATE: none", "GATE: required"
        )
        fake = FakeBoundary(
            worker_exit=19,
            draft_pr=False,
            plan_comment=required_gate_plan,
            outcome_comment=None,
        )

        self.assertEqual(run_once(self.operator_configuration(), fake), 1)
        fake.assert_blocked()

    def test_question_gate_and_pr_map_to_final_parked_states(self) -> None:
        question_plan = DEFAULT_PLAN_COMMENT.replace(
            "GATE: none", "GATE: none\nQUESTION: Which API should this use?"
        )
        required_gate_plan = DEFAULT_PLAN_COMMENT.replace(
            "GATE: none", "GATE: required"
        )
        cases = (
            (
                question_plan,
                None,
                False,
                "question",
                QUESTION_LABEL,
            ),
            (required_gate_plan, None, False, "awaiting-go", AWAITING_GO_LABEL),
            (
                DEFAULT_PLAN_COMMENT,
                """<!-- patchcue:outcome v=1 issue=7 -->
OUTCOME: pr
PR: 9""",
                True,
                "delivered",
                None,
            ),
        )
        for plan, outcome, draft_pr, state, label in cases:
            with self.subTest(state=state):
                fake = FakeBoundary(
                    plan_comment=plan,
                    outcome_comment=outcome,
                    draft_pr=draft_pr,
                )
                self.assertEqual(run_once(self.operator_configuration(), fake), 0)
                self.assertIn(f"- State: {state}", fake.worklog)
                expected = set()
                if label is not None:
                    expected.add(label)
                self.assertEqual(fake.labels, expected)

    def test_question_outcome_requires_an_actionable_question(self) -> None:
        fake = FakeBoundary(
            draft_pr=False,
            outcome_comment="""<!-- patchcue:outcome v=1 issue=7 -->
OUTCOME: question
QUESTION:
EVIDENCE: Nothing was checked.""",
        )
        self.assertEqual(run_once(self.operator_configuration(), fake), 1)
        fake.assert_blocked()
        self.assertIn("requires QUESTION", fake.worklog)

    def test_blank_question_does_not_consume_acceptance_header(self) -> None:
        for newline in ("\n", "\r\n"):
            with self.subTest(newline=newline):
                plan = DEFAULT_PLAN_COMMENT.replace(
                    "ACCEPTANCE:", "QUESTION: \nACCEPTANCE:"
                ).replace("\n", newline)
                fake = FakeBoundary(plan_comment=plan)
                self.assertEqual(run_once(self.operator_configuration(), fake), 0)
                self.assertIn("- State: delivered", fake.worklog)

    def test_last_trusted_marked_comment_wins_and_untrusted_markers_are_ignored(
        self,
    ) -> None:
        fake = FakeBoundary(
            draft_pr=False,
            outcome_comment="""<!-- patchcue:outcome v=1 issue=7 -->
OUTCOME: question
QUESTION: Which one?""",
        )
        fake.add_issue_comment(
            """<!-- patchcue:outcome v=1 issue=7 -->
OUTCOME: superseded"""
        )
        fake.add_issue_comment(
            """<!-- patchcue:outcome v=1 issue=7 -->
OUTCOME: superseded""",
            author="intruder",
        )

        self.assertEqual(run_once(self.operator_configuration(), fake), 0)
        self.assertIn("- State: question", fake.worklog)

    def test_success_without_outcome_blocks_immediately_without_a_second_attempt(
        self,
    ) -> None:
        fake = FakeBoundary(outcome_comment=None, draft_pr=False)

        self.assertEqual(run_once(self.operator_configuration(), fake), 1)
        self.assertEqual(len(fake.worker_calls), 1)
        fake.assert_blocked()
        self.assertNotIn(RUNNING_LABEL, fake.labels)
        self.assertIn(
            "Worker exited successfully without a protocol outcome. "
            "A clean exit with no outcome does not get a second attempt.",
            fake.worklog,
        )

        self.assertEqual(run_once(self.operator_configuration(), fake), 0)
        self.assertEqual(len(fake.worker_calls), 1)

    def test_closing_reference_lookup_uses_three_retries_and_injected_sleep(
        self,
    ) -> None:
        fake = FakeBoundary(closing_reference_visible_after=4)

        self.assertEqual(
            run_once(self.operator_configuration(), fake, sleep=fake.sleep), 0
        )
        self.assertEqual(fake.closing_reference_lookups, 5)
        self.assertEqual(fake.sleep_calls, [15.0, 30.0, 45.0])
        self.assertIn("- State: delivered", fake.worklog)

    def test_existing_v2_worklog_missing_review_counts_uses_zero(self) -> None:
        fake = FakeBoundary(draft_pr=False)
        fake.comment = {
            "id": 7,
            "user": {"login": "controller-user"},
            "body": """<!-- patchcue:run v=2 issue=7 -->
- Attempt: 1
- State: awaiting-review
- Base revision: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
- Invocation started: 2026-08-29T13:50:00+00:00
- Invocation finished: 2026-08-29T14:00:00+00:00
- Last process outcome: Review pending.
- Verified artifact: urn:patchcue:pull:9
- Result: Review pending.""",
        }

        parsed = find_worklog(self.operator_configuration(), 7, fake)

        assert parsed is not None
        self.assertEqual(parsed.review_proceed, 0)
        self.assertEqual(parsed.review_reject, 0)

    def test_existing_labels_are_discovered_without_rewrites(self) -> None:
        fake = FakeBoundary(author="untrusted-user")

        self.assertEqual(run_once(self.operator_configuration(), fake), 0)
        first_create_count = len(
            [call for call in fake.calls if call[:3] == ("gh", "label", "create")]
        )
        self.assertEqual(run_once(self.operator_configuration(), fake), 0)
        second_create_count = len(
            [call for call in fake.calls if call[:3] == ("gh", "label", "create")]
        )

        self.assertEqual(first_create_count, 0)
        self.assertEqual(second_create_count, 0)

    def test_unknown_fake_argv_never_fabricates_a_pull_request(self) -> None:
        fake = FakeBoundary()

        result = fake(("codex", "unknown-command"))

        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(fake.worker_calls, [])
        self.assertEqual(fake.created_pull_requests, [])


if __name__ == "__main__":
    unittest.main()
