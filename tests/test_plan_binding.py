from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta

from patchcue import AWAITING_GO_LABEL, GO_LABEL, REJECTED_LABEL
from tests.fakes import DEFAULT_OUTCOME_COMMENT, FakeBoundary, run_once
from tests.test_gate import REQUIRED_PLAN, SUPERSEDED_OUTCOME, GateFixtures

CITED_DIFF_REJECTION = "VERDICT: reject\nFINDINGS:\n- RULE 1: Tests do not assert ACCEPTANCE."


def stamp(offset_seconds: int) -> str:
    moment = datetime.now(UTC) + timedelta(seconds=offset_seconds)
    return moment.isoformat(timespec="seconds")


class PlanBindingTests(GateFixtures, unittest.TestCase):
    def plan(self, fake: FakeBoundary) -> dict[str, object]:
        return next(
            c for c in fake.comments[("issue", 7)] if "patchcue:plan v=1" in str(c["body"])
        )

    def approve_and_crash_before_resume(self, approved_at: str) -> FakeBoundary:
        """A human approves, the controller dies after the grant and before the worker runs."""
        fake = self.parked_boundary()
        fake.apply_label(GO_LABEL, actor="trusted-user", applied_at=approved_at)
        fake.outcome_comment = SUPERSEDED_OUTCOME

        def crash(checkpoint: str) -> None:
            if checkpoint == "gate-label-removal":
                raise RuntimeError("synthetic controller death")

        with self.assertRaisesRegex(RuntimeError, "synthetic controller death"):
            run_once(self.configuration(), fake, checkpoint=crash)
        return fake

    def assert_parked_for_new_approval(self, fake: FakeBoundary, reason: str) -> None:
        self.assertEqual(len(fake.worker_calls), 1)
        self.assertEqual(fake.labels, {AWAITING_GO_LABEL})
        self.assertIn("- State: awaiting-go", fake.worklog)
        self.assertIn("- Authorization: none", fake.worklog)
        self.assertIn(reason, fake.worklog)

    def test_grant_names_the_approved_plan_comment(self) -> None:
        fake = self.parked_boundary()
        plan_id = self.plan(fake)["id"]
        fake.apply_label(GO_LABEL, actor="trusted-user", applied_at=stamp(0))
        fake.outcome_comment = SUPERSEDED_OUTCOME

        run_once(self.configuration(), fake)

        self.assertRegex(
            fake.worklog,
            rf"- Authorization: Gate approved by trusted-user at \S+ for plan comment {plan_id}\n",
        )

    def test_recovery_resume_with_the_approved_plan_unchanged_still_runs(self) -> None:
        fake = self.approve_and_crash_before_resume(stamp(0))

        self.assertEqual(run_once(self.configuration(), fake), 0)

        self.assertEqual(len(fake.worker_calls), 2)

    def test_recovery_resume_after_the_plan_was_edited_parks_for_new_approval(self) -> None:
        fake = self.approve_and_crash_before_resume(stamp(0))
        self.plan(fake)["updated_at"] = stamp(30)

        self.assertEqual(run_once(self.configuration(), fake), 0)

        self.assert_parked_for_new_approval(fake, "was edited after the approval")

    def test_recovery_resume_after_the_plan_was_replaced_parks_for_new_approval(self) -> None:
        fake = self.approve_and_crash_before_resume(stamp(0))
        fake.add_issue_comment(fake.plan_comment)

        self.assertEqual(run_once(self.configuration(), fake), 0)

        self.assert_parked_for_new_approval(fake, "the trusted plan is no longer comment")

    def test_parked_again_issue_resumes_on_a_fresh_go_for_a_new_plan(self) -> None:
        fake = self.approve_and_crash_before_resume(stamp(0))
        fake.add_issue_comment(fake.plan_comment)
        run_once(self.configuration(), fake)
        fake.apply_label(GO_LABEL, actor="trusted-user", applied_at=stamp(60))

        self.assertEqual(run_once(self.configuration(), fake), 0)

        self.assertEqual(len(fake.worker_calls), 2)
        self.assertEqual(len(fake.plan_reviewer_calls), 2)
        self.assertIn("- State: superseded", fake.worklog)

    def test_edited_plan_is_not_approved_on_its_earlier_review(self) -> None:
        fake = self.approve_and_crash_before_resume(stamp(0))
        self.plan(fake)["updated_at"] = stamp(30)
        run_once(self.configuration(), fake)
        fake.apply_label(GO_LABEL, actor="trusted-user", applied_at=stamp(60))

        self.assertEqual(run_once(self.configuration(), fake), 1)

        self.assertEqual(len(fake.worker_calls), 1)
        self.assertIn("was edited after its plan review", fake.worklog)

    def test_go_applied_before_a_later_plan_edit_is_rejected(self) -> None:
        fake = self.parked_boundary()
        fake.apply_label(GO_LABEL, actor="trusted-user", applied_at=stamp(0))
        self.plan(fake)["updated_at"] = stamp(30)

        self.assertEqual(run_once(self.configuration(), fake), 0)

        self.assertEqual(len(fake.worker_calls), 1)
        self.assertEqual(fake.labels, {AWAITING_GO_LABEL})
        self.assertIn("the plan changed after the approval", fake.worklog)

    def test_repository_policy_approval_ignores_plan_edits(self) -> None:
        config = self.configuration(auto_approve_gates=True)
        fake = self.parked_boundary_auto(config)
        self.plan(fake)["updated_at"] = stamp(30)
        fake.outcome_comment = SUPERSEDED_OUTCOME

        self.assertEqual(run_once(config, fake), 0)

        self.assertEqual(len(fake.worker_calls), 2)
        self.assertIn("Gate approved by repository-policy", fake.worklog)

    def parked_boundary_auto(self, config) -> FakeBoundary:
        """Auto-approved, with the controller dead after the grant and before the worker runs."""
        fake = FakeBoundary(plan_comment=REQUIRED_PLAN, outcome_comment=None, draft_pr=False)
        run_once(config, fake)

        def crash(checkpoint: str) -> None:
            if checkpoint == "gate-label-removal":
                raise RuntimeError("synthetic controller death")

        with self.assertRaisesRegex(RuntimeError, "synthetic controller death"):
            run_once(config, fake, checkpoint=crash)
        return fake

    def test_diff_rework_after_a_new_plan_comment_parks_for_new_approval(self) -> None:
        fake = self.parked_boundary()
        fake.apply_label(GO_LABEL, actor="trusted-user", applied_at=stamp(0))
        fake.outcome_comment = DEFAULT_OUTCOME_COMMENT
        fake.draft_pr = True
        fake.reviewer_output = CITED_DIFF_REJECTION

        # The resumed worker posts its own plan comment, then the outcome.
        run_once(self.configuration(), fake, sleep=fake.sleep)

        self.assertEqual(len(fake.worker_calls), 2)
        self.assertEqual(len(fake.reviewer_calls), 1)
        self.assertIn(AWAITING_GO_LABEL, fake.labels)
        self.assertNotIn(REJECTED_LABEL, fake.labels)
        self.assertIn("- State: awaiting-go", fake.worklog)
        self.assertIn("the trusted plan is no longer comment", fake.worklog)


if __name__ == "__main__":
    unittest.main()
