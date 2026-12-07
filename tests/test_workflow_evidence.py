from __future__ import annotations

import re
import unittest
from datetime import UTC, datetime

import patchcue
from patchcue import GO_LABEL, READY_LABEL, REJECTED_LABEL, Configuration
from tests.fakes import DEFAULT_PLAN_COMMENT, FakeBoundary, run_once


class WorkflowEvidenceTests(unittest.TestCase):
    """Check that the prompts and the parser agree, not what the prompts say."""

    def configuration(self) -> Configuration:
        return Configuration(
            "synthetic/repository",
            frozenset({"trusted-user"}),
            READY_LABEL,
            ("worker",),
        )

    def prompt_block(self, prompt: str, kind: str) -> str:
        """The literal comment block of one kind (plan or outcome) in the prompt."""
        match = re.search(
            rf"^<!-- patchcue:{kind} v=1 issue=7 -->\n.*?(?=\n\n|\Z)",
            prompt,
            re.MULTILINE | re.DOTALL,
        )
        self.assertIsNotNone(match, f"no {kind} block for issue 7 in the prompt")
        return match.group(0)

    def approve(self, fake: FakeBoundary) -> None:
        fake.apply_label(
            GO_LABEL,
            actor="trusted-user",
            applied_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )

    def test_prompt_substitutes_placeholders_and_names_protocol_fields(self) -> None:
        prompt = patchcue.worker_prompt(self.configuration(), 7)
        self.assertNotIn("{{", prompt)
        self.assertIn("issue #7 in synthetic/repository", prompt)
        for token in (
            "PROTOCOL: v1",
            "GATE: none",
            "GATE: required",
            "ACCEPTANCE:",
            "EVIDENCE:",
            "QUESTION:",
            "OUTCOME: pr",
            "PR: #",
            "OUTCOME: superseded",
            "OUTCOME: question",
            "Fixes #7",
        ):
            self.assertIn(token, prompt)
        for retired in ("answered", "data-fix", "LIVE_PROOF"):
            self.assertNotIn(retired, prompt)

    def test_plan_block_from_prompt_is_a_valid_ungated_plan(self) -> None:
        prompt = patchcue.worker_prompt(self.configuration(), 7)
        fake = FakeBoundary(
            plan_comment=self.prompt_block(prompt, "plan"),
            outcome_comment=self.prompt_block(prompt, "outcome").replace(
                "#<pull request number>", "#9"
            ),
        )
        self.assertEqual(run_once(self.configuration(), fake), 0)
        self.assertIn("- State: delivered", fake.worklog)

    def test_gate_required_and_question_variants_park_the_issue(self) -> None:
        prompt = patchcue.worker_prompt(self.configuration(), 7)
        plan = self.prompt_block(prompt, "plan")
        gated = FakeBoundary(
            plan_comment=plan.replace("GATE: none", "GATE: required - risky"),
            outcome_comment=None,
        )
        self.assertEqual(run_once(self.configuration(), gated), 0)
        self.assertIn("- State: awaiting-go", gated.worklog)
        asking = FakeBoundary(
            plan_comment=plan + "\nQUESTION: Which database?", outcome_comment=None
        )
        self.assertEqual(run_once(self.configuration(), asking), 0)
        self.assertIn("- State: question", asking.worklog)

    def test_taught_outcomes_parse(self) -> None:
        prompt = patchcue.worker_prompt(self.configuration(), 7)
        marker = self.prompt_block(prompt, "outcome").splitlines()[0]
        for body, state in (
            (f"{marker}\nOUTCOME: superseded\nDuplicate of #3.", "superseded"),
            (f"{marker}\nOUTCOME: question\nQUESTION: Which one?", "question"),
        ):
            fake = FakeBoundary(outcome_comment=body)
            self.assertEqual(run_once(self.configuration(), fake), 0)
            self.assertIn(f"- State: {state}", fake.worklog)

    def test_gate_resume_gets_recovery_paragraph(self) -> None:
        fake = FakeBoundary(
            plan_comment=DEFAULT_PLAN_COMMENT.replace("GATE: none", "GATE: required"),
            outcome_comment=None,
            draft_pr=False,
        )
        self.assertEqual(run_once(self.configuration(), fake), 0)
        self.approve(fake)
        fake.outcome_comment = (
            "<!-- patchcue:outcome v=1 issue=7 -->\nOUTCOME: superseded"
        )
        self.assertEqual(run_once(self.configuration(), fake), 0)
        self.assertEqual(len(fake.worker_calls), 2)
        self.assertNotIn("This is a recovery invocation", fake.worker_calls[0][-1])
        self.assertIn("This is a recovery invocation", fake.worker_calls[1][-1])
        packet = fake.plan_reviewer_inputs[0]
        self.assertIn("VERDICT: proceed|reject", packet)
        self.assertIn("- RULE N:", packet)

    def test_diff_rejection_reworks_once_then_stops(self) -> None:
        fake = FakeBoundary(
            reviewer_output="VERDICT: reject\nFINDINGS:\n- RULE 2: No tests."
        )
        self.assertEqual(run_once(self.configuration(), fake), 0)
        self.assertEqual(len(fake.worker_calls), 2)
        self.assertIn("<!-- patchcue:review v=1 sha=", fake.worker_calls[1][-1])
        packet = fake.reviewer_inputs[0]
        self.assertIn("VERDICT: proceed|reject", packet)
        self.assertIn("- RULE N:", packet)
        self.assertIn(REJECTED_LABEL, fake.labels)
        self.assertIn("- Review reject: 2", fake.worklog)
        self.assertEqual(run_once(self.configuration(), fake), 0)
        self.assertEqual(len(fake.worker_calls), 2)
        self.assertEqual(len(fake.reviewer_calls), 1)

    def test_plan_rejection_reworks_once_then_stops(self) -> None:
        fake = FakeBoundary(
            plan_comment=DEFAULT_PLAN_COMMENT.replace("GATE: none", "GATE: required"),
            outcome_comment=None,
            draft_pr=False,
            plan_reviewer_output="VERDICT: reject\nFINDINGS:\n- RULE 3: Hidden risk.",
        )
        self.assertEqual(run_once(self.configuration(), fake), 0)
        self.approve(fake)
        self.assertEqual(run_once(self.configuration(), fake), 0)
        self.approve(fake)
        self.assertEqual(run_once(self.configuration(), fake), 0)
        self.assertEqual(len(fake.worker_calls), 2)
        self.assertIn("<!-- patchcue:plan-review v=1 id=", fake.worker_calls[1][-1])
        self.assertEqual(len(fake.plan_reviewer_calls), 2)
        self.assertIn(REJECTED_LABEL, fake.labels)
        self.assertEqual(fake.reviewer_calls, [])
        self.assertEqual(run_once(self.configuration(), fake), 0)
        self.assertEqual(len(fake.worker_calls), 2)
