from __future__ import annotations

import json
import re
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

from patchcue import (
    AWAITING_GO_LABEL,
    GO_LABEL,
    QUESTION_LABEL,
    READY_LABEL,
    REJECTED_LABEL,
    Configuration,
    OperatorConfiguration,
    RegisteredRepository,
    build_status_report,
    dry_run,
)
from tests.fakes import DEFAULT_PLAN_COMMENT, FakeBoundary, run_once

REQUIRED_PLAN = DEFAULT_PLAN_COMMENT.replace("GATE: none", "GATE: required")
SUPERSEDED_OUTCOME = """<!-- patchcue:outcome v=1 issue=7 -->
OUTCOME: superseded"""
CITED_PLAN_REJECTION = "VERDICT: reject\nFINDINGS:\n- RULE 2: No test named."
UNCITED_PLAN_REJECTION = "VERDICT: reject\nFINDINGS:\n- Looks risky."


class GateFixtures:
    def configuration(
        self,
        *,
        gate_surfaces: tuple[str, ...] = (),
        auto_approve_gates: bool = False,
    ) -> Configuration:
        return Configuration(
            "synthetic/repository",
            frozenset({"trusted-user"}),
            READY_LABEL,
            ("worker",),
            gate_surfaces,
            auto_approve_gates=auto_approve_gates,
        )

    def operator(self, root: Path) -> OperatorConfiguration:
        checkout = root / "checkout"
        runtime = root / "runtime"
        checkout.mkdir()
        runtime.mkdir()
        return OperatorConfiguration(
            (
                RegisteredRepository(
                    checkout,
                    self.configuration(),
                    0,
                ),
            ),
            runtime,
            60,
            3,
        )

    def parked_boundary(self) -> FakeBoundary:
        fake = FakeBoundary(
            plan_comment=REQUIRED_PLAN,
            outcome_comment=None,
            draft_pr=False,
        )
        self.assertEqual(run_once(self.configuration(), fake), 0)
        self.assertEqual(fake.labels, {AWAITING_GO_LABEL})
        return fake


class GateTests(GateFixtures, unittest.TestCase):
    def test_gate_accepts_an_evidence_suffix(self) -> None:
        annotated = DEFAULT_PLAN_COMMENT.replace(
            "GATE: none", "GATE: required — approved on 2026-09-21"
        )
        fake = FakeBoundary(plan_comment=annotated, outcome_comment=None, draft_pr=False)

        self.assertEqual(run_once(self.configuration(), fake), 0)

        self.assertEqual(fake.labels, {AWAITING_GO_LABEL})
        self.assertIn("- State: awaiting-go", fake.worklog)

    def test_gate_value_outside_the_enum_still_blocks(self) -> None:
        fake = FakeBoundary(
            plan_comment=DEFAULT_PLAN_COMMENT.replace("GATE: none", "GATE: maybe"),
            outcome_comment=None,
            draft_pr=False,
        )

        self.assertEqual(run_once(self.configuration(), fake), 1)

        self.assertIn("Worker plan has an invalid GATE.", fake.worklog)

    def test_required_plan_parks_without_branch_or_same_cycle_resume(self) -> None:
        fake = self.parked_boundary()

        self.assertEqual(len(fake.worker_calls), 1)
        self.assertNotIn("recovery invocation", fake.worker_calls[0][-1])
        self.assertEqual(fake.created_branches, [])
        self.assertEqual(fake.created_pull_requests, [])
        self.assertIn("- State: awaiting-go", fake.worklog)

    def test_allowed_author_go_resumes_once_and_records_actor_and_time(self) -> None:
        fake = self.parked_boundary()
        approval_time = datetime.now(UTC).isoformat(timespec="seconds")
        fake.apply_label(
            GO_LABEL,
            actor="trusted-user",
            applied_at=approval_time,
        )
        fake.outcome_comment = SUPERSEDED_OUTCOME

        self.assertEqual(run_once(self.configuration(), fake), 0)

        self.assertEqual(len(fake.worker_calls), 2)
        self.assertIn("recovery invocation", fake.worker_calls[1][-1])
        self.assertNotIn(GO_LABEL, fake.labels)
        self.assertIn("- State: superseded", fake.worklog)
        self.assertIn(
            f"Gate approved by trusted-user at {approval_time}",
            fake.worklog,
        )

        self.assertEqual(run_once(self.configuration(), fake), 0)
        self.assertEqual(len(fake.worker_calls), 2)

    def test_worker_context_uses_current_issue_on_each_invocation(self) -> None:
        fake = FakeBoundary(
            plan_comment=REQUIRED_PLAN, outcome_comment=None, draft_pr=False
        )
        snapshots = []
        paths = []

        def boundary(argv, cwd=None):
            if argv[0] == "worker":
                prompt = argv[-1]
                path = Path(re.search(r"^Issue snapshot: (.+)$", prompt, re.MULTILINE)[1])
                self.assertEqual(path.parent.parent, Path(fake.worktree_metadata[str(cwd)].name))
                snapshots.append(json.loads(path.read_text()))
                paths.append(path)
                self.assertNotIn("ordinary requirements", prompt)
            return fake(argv, cwd)

        config = Configuration(
            "synthetic/repository", frozenset({"trusted-user"}), READY_LABEL, ("worker",)
        )
        self.assertEqual(run_once(config, boundary, reviewer_runner=fake.run_reviewer), 0)
        self.assertEqual(snapshots[0]["body"], fake.issue_body)
        self.assertIn({"name": "patchcue:running"}, snapshots[0]["labels"])
        self.assertNotIn({"name": READY_LABEL}, snapshots[0]["labels"])
        self.assertFalse(paths[0].exists())

        fake.add_issue_comment("New facts for the gate.")
        fake.apply_label(GO_LABEL, actor="trusted-user", applied_at=datetime.now(UTC).isoformat())
        fake.outcome_comment = SUPERSEDED_OUTCOME
        self.assertEqual(run_once(config, boundary, reviewer_runner=fake.run_reviewer), 0)
        self.assertIn("recovery invocation", fake.worker_calls[1][-1])
        self.assertIn("New facts for the gate.", [c["body"] for c in snapshots[1]["comments"]])
        self.assertNotIn({"name": GO_LABEL}, snapshots[1]["labels"])
        self.assertFalse(paths[1].exists())
        self.assertEqual(sum(call[:3] == ("gh", "issue", "view") for call in fake.calls), 2)

    def test_repository_policy_resumes_required_gate_without_go_label(self) -> None:
        config = self.configuration(auto_approve_gates=True)
        fake = FakeBoundary(
            plan_comment=REQUIRED_PLAN,
            outcome_comment=None,
            draft_pr=False,
        )

        self.assertEqual(run_once(config, fake), 0)
        self.assertEqual(fake.labels, {AWAITING_GO_LABEL})
        self.assertEqual(len(fake.worker_calls), 1)

        fake.outcome_comment = SUPERSEDED_OUTCOME
        self.assertEqual(run_once(config, fake), 0)

        self.assertEqual(len(fake.worker_calls), 2)
        self.assertIn("recovery invocation", fake.worker_calls[1][-1])
        self.assertNotIn(GO_LABEL, fake.labels)
        self.assertIn("Gate approved by repository-policy", fake.worklog)
        self.assertIn("- State: superseded", fake.worklog)

    def test_controller_go_is_rejected_and_removed(self) -> None:
        fake = self.parked_boundary()
        fake.apply_label(
            GO_LABEL,
            actor="controller-user",
            applied_at="2026-09-02T19:35:00Z",
        )

        self.assertEqual(run_once(self.configuration(), fake), 0)

        self.assertEqual(len(fake.worker_calls), 1)
        self.assertEqual(fake.labels, {AWAITING_GO_LABEL})
        self.assertIn("controller and worker self-approval", fake.worklog)
        self.assertIn("controller-user at 2026-09-02T19:35:00Z", fake.worklog)

    def test_untrusted_go_is_rejected_and_removed(self) -> None:
        fake = self.parked_boundary()
        fake.apply_label(
            GO_LABEL,
            actor="intruder",
            applied_at="2026-09-02T19:37:00Z",
        )

        self.assertEqual(run_once(self.configuration(), fake), 0)

        self.assertEqual(len(fake.worker_calls), 1)
        self.assertEqual(fake.labels, {AWAITING_GO_LABEL})
        self.assertIn("actor is not an allowed author", fake.worklog)

    def test_crash_after_go_removal_resumes_the_recorded_attempt(self) -> None:
        fake = self.parked_boundary()
        fake.apply_label(
            GO_LABEL,
            actor="trusted-user",
            applied_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        fake.outcome_comment = SUPERSEDED_OUTCOME

        def crash(checkpoint: str) -> None:
            if checkpoint == "gate-label-removal":
                raise RuntimeError("synthetic controller death")

        with self.assertRaisesRegex(RuntimeError, "synthetic controller death"):
            run_once(self.configuration(), fake, checkpoint=crash)

        self.assertNotIn(GO_LABEL, fake.labels)
        self.assertIn("- Attempt: 2", fake.worklog)
        self.assertIn("Gate approved by trusted-user", fake.worklog)
        self.assertEqual(len(fake.worker_calls), 1)

        self.assertEqual(run_once(self.configuration(), fake), 0)
        self.assertEqual(len(fake.worker_calls), 2)
        self.assertIn("- State: superseded", fake.worklog)

    def test_crash_after_gate_worker_exit_does_not_allow_a_second_resume(self) -> None:
        fake = self.parked_boundary()
        fake.apply_label(
            GO_LABEL,
            actor="trusted-user",
            applied_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )

        def crash(checkpoint: str) -> None:
            if checkpoint == "worker-exit":
                raise RuntimeError("synthetic controller death")

        with self.assertRaisesRegex(RuntimeError, "synthetic controller death"):
            run_once(self.configuration(), fake, checkpoint=crash)

        self.assertEqual(len(fake.worker_calls), 2)
        self.assertEqual(run_once(self.configuration(), fake), 1)
        self.assertEqual(len(fake.worker_calls), 2)
        self.assertIn("- State: blocked", fake.worklog)
        self.assertIn("Authorized gate resume exited", fake.worklog)

    def test_gate_surface_widens_instance_plan_from_evidence_files(self) -> None:
        plan = DEFAULT_PLAN_COMMENT.replace(
            "- synthetic evidence", "- config/access/policy.toml"
        )
        fake = FakeBoundary(plan_comment=plan, outcome_comment=None, draft_pr=False)

        self.assertEqual(
            run_once(
                self.configuration(gate_surfaces=("config/access/**",)),
                fake,
            ),
            0,
        )

        self.assertIn("- State: awaiting-go", fake.worklog)
        self.assertEqual(fake.labels, {AWAITING_GO_LABEL})

    def test_status_and_dry_run_show_parked_age_and_stale_exit_signal(self) -> None:
        fake = self.parked_boundary()
        assert fake.comment is not None
        fake.comment["body"] = re.sub(
            r"^- Invocation finished: .+$",
            "- Invocation finished: 2026-08-20T00:00:00+00:00",
            str(fake.comment["body"]),
            flags=re.MULTILINE,
        )
        with tempfile.TemporaryDirectory() as temporary:
            operator = self.operator(Path(temporary))

            dry_report = dry_run(operator, fake)
            report = build_status_report(
                operator,
                fake,
                current_time=datetime(2026, 9, 2, 12, tzinfo=UTC),
            )

        self.assertIn("#7:awaiting-go:age=", dry_report)
        self.assertIn("#7:awaiting-go:age=13d 12h", report.text)
        self.assertEqual(report.stale_parked_count, 1)


    def test_status_and_dry_run_report_an_inconsistent_parked_issue_in_place(self) -> None:
        fake = self.parked_boundary()
        fake.labels.add(QUESTION_LABEL)
        with tempfile.TemporaryDirectory() as temporary:
            operator = self.operator(Path(temporary))

            dry_report = dry_run(operator, fake)
            report = build_status_report(operator, fake)

        self.assertIn("#7:inconsistent:issue #7 has multiple parked labels", dry_report)
        self.assertIn("#7:inconsistent:issue #7 has multiple parked labels", report.text)
        self.assertIn("linked-draft-pr=", report.text)
        self.assertEqual(report.stale_parked_count, 0)

class PlanReviewGateTests(GateFixtures, unittest.TestCase):
    """Plan review runs once, before a gate resume, only for gated plans."""

    def test_non_gated_plan_never_triggers_plan_review(self) -> None:
        fake = FakeBoundary()  # default GATE: none

        self.assertEqual(run_once(self.configuration(), fake), 0)

        self.assertEqual(fake.plan_reviewer_calls, [])

    def test_proceed_resumes_and_posts_one_marked_issue_comment(self) -> None:
        fake = self.parked_boundary()
        fake.apply_label(
            GO_LABEL,
            actor="trusted-user",
            applied_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        fake.outcome_comment = SUPERSEDED_OUTCOME

        self.assertEqual(run_once(self.configuration(), fake), 0)

        self.assertEqual(len(fake.plan_reviewer_calls), 1)
        self.assertIn("AUTHENTICATED MARKED PLAN", fake.plan_reviewer_inputs[0])
        self.assertNotIn("PULL REQUEST DIFF", fake.plan_reviewer_inputs[0])
        self.assertEqual(len(fake.worker_calls), 2)
        self.assertIn("- State: superseded", fake.worklog)
        self.assertIn("- Review proceed: 1", fake.worklog)
        plan_reviews = [
            comment
            for comment in fake.comments[("issue", 7)]
            if str(comment["body"]).startswith("<!-- patchcue:plan-review")
        ]
        self.assertEqual(len(plan_reviews), 1)

    def test_first_cited_reject_grants_one_plan_rework(self) -> None:
        fake = self.parked_boundary()
        fake.plan_reviewer_output = CITED_PLAN_REJECTION
        fake.apply_label(
            GO_LABEL,
            actor="trusted-user",
            applied_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )

        self.assertEqual(run_once(self.configuration(), fake), 0)

        self.assertEqual(len(fake.worker_calls), 2)
        rework_prompt = fake.worker_calls[1][-1]
        self.assertIn("recovery invocation", rework_prompt)
        self.assertIn("If this prompt ends with a rework instruction", rework_prompt)
        self.assertIn("post a revised marked plan", rework_prompt)
        self.assertIn("plan review rejected the marked plan in issue #7", rework_prompt)
        self.assertIn("<!-- patchcue:plan-review v=1 id=", rework_prompt)
        self.assertNotIn("No test named", rework_prompt)
        self.assertEqual(fake.labels, {AWAITING_GO_LABEL})
        self.assertIn("- State: awaiting-go", fake.worklog)
        self.assertIn("- Attempt: 2", fake.worklog)
        self.assertIn("- Review reject: 1", fake.worklog)

    def test_second_cited_reject_parks_as_rejected_without_another_rework(self) -> None:
        fake = self.parked_boundary()
        fake.plan_reviewer_output = CITED_PLAN_REJECTION
        fake.apply_label(
            GO_LABEL,
            actor="trusted-user",
            applied_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        self.assertEqual(run_once(self.configuration(), fake), 0)
        fake.apply_label(
            GO_LABEL,
            actor="trusted-user",
            applied_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )

        self.assertEqual(run_once(self.configuration(), fake), 0)

        self.assertEqual(len(fake.worker_calls), 2)
        self.assertEqual(len(fake.plan_reviewer_calls), 2)
        self.assertEqual(fake.labels, {REJECTED_LABEL})
        self.assertIn("- State: rejected", fake.worklog)
        self.assertIn("- Review reject: 2", fake.worklog)
        self.assertIn("Plan review rejected the plan for issue #7", fake.worklog)

    def test_reworked_plan_that_proceeds_resumes_the_worker(self) -> None:
        fake = self.parked_boundary()
        fake.plan_reviewer_output = CITED_PLAN_REJECTION
        fake.apply_label(
            GO_LABEL,
            actor="trusted-user",
            applied_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        self.assertEqual(run_once(self.configuration(), fake), 0)
        fake.plan_reviewer_output = "VERDICT: proceed\nFINDINGS:\n- None."
        fake.outcome_comment = SUPERSEDED_OUTCOME
        fake.apply_label(
            GO_LABEL,
            actor="trusted-user",
            applied_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )

        self.assertEqual(run_once(self.configuration(), fake), 0)

        self.assertEqual(len(fake.worker_calls), 3)
        self.assertNotIn("plan review rejected", fake.worker_calls[2][-1])
        self.assertIn("- State: superseded", fake.worklog)
        self.assertIn("- Review reject: 1", fake.worklog)
        self.assertIn("- Review proceed: 1", fake.worklog)

    def test_uncited_reject_resumes_without_findings(self) -> None:
        fake = self.parked_boundary()
        fake.plan_reviewer_output = UNCITED_PLAN_REJECTION
        fake.apply_label(
            GO_LABEL,
            actor="trusted-user",
            applied_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        fake.outcome_comment = SUPERSEDED_OUTCOME

        self.assertEqual(run_once(self.configuration(), fake), 0)

        self.assertEqual(len(fake.worker_calls), 2)
        self.assertIn("- State: superseded", fake.worklog)
        self.assertIn("- Review proceed: 1", fake.worklog)
        plan_review = next(
            comment
            for comment in fake.comments[("issue", 7)]
            if str(comment["body"]).startswith("<!-- patchcue:plan-review")
        )
        self.assertEqual(str(plan_review["body"]).split("FINDINGS:\n")[1], "- None.")

    def test_restart_after_plan_review_does_not_reinvoke_the_reviewer(self) -> None:
        fake = self.parked_boundary()
        fake.apply_label(
            GO_LABEL,
            actor="trusted-user",
            applied_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        fake.outcome_comment = SUPERSEDED_OUTCOME

        def crash(checkpoint: str) -> None:
            if checkpoint == "gate-resume-persistence":
                raise RuntimeError("synthetic controller death")

        with self.assertRaisesRegex(RuntimeError, "synthetic controller death"):
            run_once(self.configuration(), fake, checkpoint=crash)

        self.assertEqual(len(fake.plan_reviewer_calls), 1)
        self.assertEqual(fake.labels, {AWAITING_GO_LABEL, GO_LABEL})

        self.assertEqual(run_once(self.configuration(), fake), 0)

        self.assertEqual(len(fake.plan_reviewer_calls), 1)
        self.assertEqual(len(fake.worker_calls), 2)
        self.assertIn("- State: superseded", fake.worklog)

    def test_plan_reviewer_timeout_blocks_without_resuming(self) -> None:
        fake = self.parked_boundary()
        fake.plan_reviewer_timeout = True
        fake.apply_label(
            GO_LABEL,
            actor="trusted-user",
            applied_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )

        self.assertEqual(run_once(self.configuration(), fake), 1)

        self.assertEqual(len(fake.worker_calls), 1)
        self.assertIn("- State: blocked", fake.worklog)
        self.assertIn("Plan reviewer exceeded review_timeout_seconds", fake.worklog)


if __name__ == "__main__":
    unittest.main()
