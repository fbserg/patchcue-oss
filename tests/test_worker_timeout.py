from __future__ import annotations

import subprocess
import tempfile
import unittest
from collections.abc import Sequence
from pathlib import Path

from patchcue import (
    AWAITING_GO_LABEL,
    BLOCKED_LABEL,
    GO_LABEL,
    READY_LABEL,
    CommandTimeoutError,
    Configuration,
    repository_runner,
)
from tests.fakes import DEFAULT_PLAN_COMMENT, FakeBoundary, run_once


SUPERSEDED_OUTCOME = """<!-- patchcue:outcome v=1 issue=7 -->
OUTCOME: superseded"""


class TimeoutBoundary(FakeBoundary):
    def __init__(
        self,
        *,
        timeout_attempts: frozenset[int] = frozenset({1}),
        post_before_timeout: bool = False,
        **kwargs: object,
    ) -> None:
        super().__init__(**kwargs)
        self.timeout_attempts = timeout_attempts
        self.post_before_timeout = post_before_timeout
        self.worker_attempts = 0

    def __call__(
        self, argv: Sequence[str], cwd: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        call = tuple(argv)
        if call[:1] != ("worker",):
            return super().__call__(call, cwd)
        self.calls.append(call)
        self.record_worker_cwd(cwd)
        self.worker_attempts += 1
        if self.worker_attempts in self.timeout_attempts:
            self.worker_calls.append(call)
            if self.post_before_timeout:
                if self.plan_comment is not None:
                    self.add_issue_comment(self.plan_comment)
                if self.outcome_comment is not None:
                    self.add_issue_comment(self.outcome_comment)
                if self.draft_pr:
                    self.draft_pr_visible = True
            raise CommandTimeoutError(60)
        return self._invoke_worker(call)


class WorkerTimeoutTests(unittest.TestCase):
    def configuration(self) -> Configuration:
        return Configuration(
            "synthetic/repository",
            frozenset({"trusted-user"}),
            READY_LABEL,
            ("worker",),
        )

    def lock_path(self) -> Path:
        directory = self.enterContext(tempfile.TemporaryDirectory())
        return Path(directory) / "patchcue.lock"

    def test_timeout_is_durable_then_one_restart_can_deliver(self) -> None:
        fake = TimeoutBoundary()
        lock = self.lock_path()

        self.assertEqual(run_once(self.configuration(), fake, lock), 0)
        self.assertIn("- State: incomplete", fake.worklog)
        self.assertNotIn("- Invocation finished: pending", fake.worklog)
        self.assertIn(
            "- Last process outcome: Worker command exceeded configured timeout "
            "of 60 seconds.",
            fake.worklog,
        )
        self.assertIn(
            "Worker command exceeded configured timeout of 60 seconds.", fake.worklog
        )

        self.assertEqual(run_once(self.configuration(), fake, lock), 0)
        self.assertEqual(len(fake.worker_calls), 2)
        self.assertIn("recovery invocation", fake.worker_calls[1][-1])
        self.assertIn("- Attempt: 2", fake.worklog)
        self.assertIn("- State: delivered", fake.worklog)
        self.assertIn(
            "Worker command exceeded configured timeout of 60 seconds.", fake.worklog
        )

    def test_second_timeout_blocks_with_the_exact_cause(self) -> None:
        fake = TimeoutBoundary(
            timeout_attempts=frozenset({1, 2}),
            draft_pr=False,
            plan_comment=None,
            outcome_comment=None,
        )
        lock = self.lock_path()

        self.assertEqual(run_once(self.configuration(), fake, lock), 0)
        self.assertEqual(run_once(self.configuration(), fake, lock), 1)

        self.assertEqual(len(fake.worker_calls), 2)
        self.assertEqual(fake.labels, {BLOCKED_LABEL})
        self.assertIn("- State: blocked", fake.worklog)
        self.assertIn(
            "Worker command exceeded configured timeout of 60 seconds.", fake.worklog
        )

    def test_valid_outcome_posted_before_timeout_is_reconciled(self) -> None:
        fake = TimeoutBoundary(
            post_before_timeout=True,
            draft_pr=False,
            plan_comment=DEFAULT_PLAN_COMMENT,
            outcome_comment=SUPERSEDED_OUTCOME,
        )
        lock = self.lock_path()

        self.assertEqual(run_once(self.configuration(), fake, lock), 0)

        self.assertEqual(len(fake.worker_calls), 1)
        self.assertIn("- State: superseded", fake.worklog)
        self.assertNotIn("- State: incomplete", fake.worklog)
        self.assertNotIn("- Invocation finished: pending", fake.worklog)
        self.assertIn(
            "- Last process outcome: Worker command exceeded configured timeout "
            "of 60 seconds.",
            fake.worklog,
        )
        self.assertIn(
            "Worker command exceeded configured timeout of 60 seconds.", fake.worklog
        )

    def test_timeout_exit_survives_a_crash_before_terminal_publication(self) -> None:
        fake = TimeoutBoundary()
        lock = self.lock_path()

        def crash(checkpoint: str) -> None:
            if checkpoint == "before-terminal-publication":
                raise RuntimeError("synthetic controller death")

        with self.assertRaisesRegex(RuntimeError, "synthetic controller death"):
            run_once(self.configuration(), fake, lock, checkpoint=crash)

        self.assertIn("- State: running", fake.worklog)
        self.assertNotIn("- Invocation finished: pending", fake.worklog)
        self.assertIn(
            "- Last process outcome: Worker command exceeded configured timeout "
            "of 60 seconds.",
            fake.worklog,
        )

        self.assertEqual(run_once(self.configuration(), fake, lock), 0)
        self.assertEqual(len(fake.worker_calls), 2)
        self.assertIn("- State: delivered", fake.worklog)
        self.assertIn(
            "Worker command exceeded configured timeout of 60 seconds.", fake.worklog
        )

    def test_linked_pr_posted_before_timeout_is_reviewed_in_the_same_run(self) -> None:
        fake = TimeoutBoundary(post_before_timeout=True)
        lock = self.lock_path()

        self.assertEqual(run_once(self.configuration(), fake, lock), 0)

        self.assertEqual(len(fake.worker_calls), 1)
        self.assertEqual(len(fake.reviewer_calls), 1)
        self.assertIn("- State: delivered", fake.worklog)
        self.assertIn(
            "Worker command exceeded configured timeout of 60 seconds.", fake.worklog
        )

    def test_gate_authorization_and_timeout_are_both_preserved(self) -> None:
        required_plan = DEFAULT_PLAN_COMMENT.replace("GATE: none", "GATE: required")
        fake = TimeoutBoundary(
            timeout_attempts=frozenset({2}),
            draft_pr=False,
            plan_comment=required_plan,
            outcome_comment=None,
        )
        lock = self.lock_path()

        self.assertEqual(run_once(self.configuration(), fake, lock), 0)
        self.assertEqual(fake.labels, {AWAITING_GO_LABEL})
        fake.apply_label(
            GO_LABEL,
            actor="trusted-user",
            applied_at="2099-01-01T00:00:00Z",
        )

        self.assertEqual(run_once(self.configuration(), fake, lock), 1)

        self.assertEqual(len(fake.worker_calls), 2)
        self.assertEqual(fake.labels, {BLOCKED_LABEL})
        self.assertIn("Gate approved by trusted-user", fake.worklog)
        self.assertIn(
            "Worker command exceeded configured timeout of 60 seconds.", fake.worklog
        )

    def test_clean_exit_invokes_worker_once_but_timeout_invokes_it_twice(
        self,
    ) -> None:
        """A clean exit with no outcome never earns a second worker session;
        a timeout with no outcome still gets its one bounded retry."""
        clean_exit_fake = FakeBoundary(outcome_comment=None, draft_pr=False)
        lock = self.lock_path()

        self.assertEqual(run_once(self.configuration(), clean_exit_fake, lock), 1)
        self.assertEqual(len(clean_exit_fake.worker_calls), 1)
        self.assertEqual(clean_exit_fake.labels, {BLOCKED_LABEL})

        timeout_fake = TimeoutBoundary()
        lock = self.lock_path()

        self.assertEqual(run_once(self.configuration(), timeout_fake, lock), 0)
        self.assertEqual(run_once(self.configuration(), timeout_fake, lock), 0)
        self.assertEqual(len(timeout_fake.worker_calls), 2)
        self.assertIn("- State: delivered", timeout_fake.worklog)

    def test_repository_runner_raises_the_narrow_timeout_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runner = repository_runner(Path(directory), 0.2)

            with self.assertRaisesRegex(
                CommandTimeoutError,
                "command exceeded configured timeout of 0.2 seconds",
            ):
                runner(("python3", "-c", "import time; time.sleep(30)"))


if __name__ == "__main__":
    unittest.main()
