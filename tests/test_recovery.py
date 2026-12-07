from __future__ import annotations

import fcntl
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from patchcue import (
    AWAITING_GO_LABEL,
    BLOCKED_LABEL,
    QUESTION_LABEL,
    READY_LABEL,
    REJECTED_LABEL,
    RUNNING_LABEL,
    Configuration,
    render_worklog,
)
from tests.fakes import DEFAULT_OUTCOME_COMMENT, DEFAULT_PLAN_COMMENT, FakeBoundary, run_once


class RecoveryTests(unittest.TestCase):
    def configuration(self) -> Configuration:
        return Configuration(
            "synthetic/repository",
            frozenset({"trusted-user"}),
            READY_LABEL,
            ("worker",),
        )

    def stale_running(
        self, *, attempt: int = 1, draft_pr: bool = False
    ) -> FakeBoundary:
        fake = FakeBoundary(
            draft_pr=draft_pr,
            existing_draft_pr=draft_pr,
            outcome_comment=DEFAULT_OUTCOME_COMMENT if draft_pr else None,
        )
        fake.labels = {RUNNING_LABEL}
        fake.comment = {
            "id": 101,
            "user": {"login": "controller-user"},
            "body": render_worklog(
                7,
                attempt=attempt,
                state="running",
                base_revision="b" * 40,
                invocation_started_at="synthetic-time",
                invocation_finished_at="pending",
                process_outcome="invocation pending",
                artifact="none",
                detail="Worker invocation pending.",
            ),
        }
        return fake

    def test_draft_pr_wins_over_stale_worker_state(self) -> None:
        fake = self.stale_running(draft_pr=True)

        self.assertEqual(run_once(self.configuration(), fake), 0)

        self.assertEqual(fake.worker_calls, [])
        self.assertIn("- State: delivered", fake.worklog)

    def test_first_unresolved_attempt_is_persisted_then_resumed_once(self) -> None:
        fake = self.stale_running()

        self.assertEqual(run_once(self.configuration(), fake), 1)

        self.assertEqual(len(fake.worker_calls), 1)
        self.assertEqual(fake.worker_calls[0][0], "worker")
        self.assertIn("recovery invocation", fake.worker_calls[0][-1])
        self.assertIn("- Attempt: 2", fake.worklog)

    def test_second_unresolved_attempt_blocks_without_worker(self) -> None:
        fake = self.stale_running(attempt=2)

        self.assertEqual(run_once(self.configuration(), fake), 1)

        self.assertEqual(fake.worker_calls, [])
        fake.assert_blocked()

    def test_existing_blocked_worklog_is_not_resumed(self) -> None:
        fake = self.stale_running(attempt=2)
        fake.comment["body"] = str(fake.comment["body"]).replace(
            "State: running", "State: blocked"
        )

        self.assertEqual(run_once(self.configuration(), fake), 0)

        self.assertEqual(fake.worker_calls, [])
        self.assertIn("- State: blocked", fake.worklog)
        self.assertNotIn(RUNNING_LABEL, fake.labels)

    def test_blocked_issue_relabelled_ready_starts_the_next_attempt(self) -> None:
        fake = self.stale_running(attempt=1)
        fake.comment["body"] = (
            str(fake.comment["body"])
            .replace("State: running", "State: blocked")
            .replace("Last process outcome: pending", "Last process outcome: Worker plan has an invalid GATE.")
        )
        fake.labels = {READY_LABEL}
        fake.plan_comment = DEFAULT_PLAN_COMMENT
        fake.outcome_comment = DEFAULT_OUTCOME_COMMENT
        fake.draft_pr = True

        self.assertEqual(run_once(self.configuration(), fake), 0)

        self.assertEqual(len(fake.worker_calls), 1)
        self.assertIn("- Attempt: 2", fake.worklog)
        self.assertIn("- State: delivered", fake.worklog)
        self.assertNotIn(BLOCKED_LABEL, fake.labels)
        self.assertNotIn(READY_LABEL, fake.labels)

    def test_os_lock_exits_without_mutation_and_persists_after_controller_kill(
        self,
    ) -> None:
        fake = FakeBoundary()
        with tempfile.TemporaryDirectory() as directory:
            lock = Path(directory) / "patchcue.lock"
            descriptor = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(run_once(self.configuration(), fake, lock), 0)
            self.assertEqual(fake.mutations, [])
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)
            self.assertEqual(run_once(self.configuration(), fake, lock), 0)
        self.assertEqual(len(fake.worker_calls), 1)

    def test_controller_kill_does_not_release_lock_held_by_live_worker(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            lock = Path(directory) / "controller.lock"
            program = """import subprocess, sys
from pathlib import Path
from patchcue import _held_lock_descriptors, process_lock
with process_lock(Path(sys.argv[1])):
    subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(3)'], pass_fds=tuple(_held_lock_descriptors))
    print('ready', flush=True)
    import time; time.sleep(30)
"""
            controller = subprocess.Popen(
                [sys.executable, "-c", program, str(lock)],
                stdout=subprocess.PIPE,
                text=True,
            )
            assert controller.stdout is not None
            self.assertEqual(controller.stdout.readline().strip(), "ready")
            os.kill(controller.pid, signal.SIGKILL)
            controller.wait()
            controller.stdout.close()
            contender = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(contender)

    def test_faults_after_each_durable_boundary_leave_one_recoverable_worklog(
        self,
    ) -> None:
        for stage in (
            "discovery",
            "worklog-creation",
            "attempt-persistence",
            "label-claim",
            "worker-start",
            "worker-exit",
            "before-terminal-publication",
            "after-worklog-publication",
        ):
            with self.subTest(stage=stage):
                fake = FakeBoundary()

                def crash(checkpoint: str, expected_stage: str = stage) -> None:
                    if checkpoint == expected_stage:
                        raise RuntimeError("synthetic controller death")

                with self.assertRaisesRegex(RuntimeError, "synthetic controller death"):
                    run_once(self.configuration(), fake, checkpoint=crash)
                if fake.comment is not None:
                    self.assertEqual(fake.worklog.count("<!-- patchcue:run"), 1)

    def test_crash_after_worklog_publication_reconciles_without_worker(self) -> None:
        outcome = """<!-- patchcue:outcome v=1 issue=7 -->
OUTCOME: superseded"""
        fake = FakeBoundary(
            outcome_comment=outcome,
            pull_request_state="CLOSED",
        )

        def crash(checkpoint: str) -> None:
            if checkpoint == "after-worklog-publication":
                raise RuntimeError("synthetic controller death")

        with self.assertRaisesRegex(RuntimeError, "synthetic controller death"):
            run_once(self.configuration(), fake, checkpoint=crash)
        self.assertIn("- State: superseded", fake.worklog)
        self.assertIn(RUNNING_LABEL, fake.labels)

        self.assertEqual(run_once(self.configuration(), fake), 0)
        self.assertEqual(len(fake.worker_calls), 1)
        self.assertIn("- State: superseded", fake.worklog)
        self.assertNotIn(RUNNING_LABEL, fake.labels)

    def test_terminal_publication_crash_restores_blocked_label_on_restart(self) -> None:
        fake = FakeBoundary(worker_exit=9, draft_pr=False, outcome_comment=None)

        def crash(checkpoint: str) -> None:
            if checkpoint == "before-terminal-publication":
                raise RuntimeError("synthetic controller death")

        with self.assertRaisesRegex(RuntimeError, "synthetic controller death"):
            run_once(self.configuration(), fake, checkpoint=crash)
        self.assertNotIn(BLOCKED_LABEL, fake.labels)
        self.assertEqual(run_once(self.configuration(), fake), 1)
        fake.assert_blocked()

    def test_unfiltered_terminal_reconciliation_repairs_each_partial_label_state(
        self,
    ) -> None:
        for state, labels, expected in (
            ("blocked", {READY_LABEL, RUNNING_LABEL}, {BLOCKED_LABEL}),
            ("blocked", {READY_LABEL, RUNNING_LABEL, BLOCKED_LABEL}, {BLOCKED_LABEL}),
            ("blocked", {RUNNING_LABEL}, {BLOCKED_LABEL}),
            (
                "question",
                {READY_LABEL, RUNNING_LABEL},
                {QUESTION_LABEL},
            ),
            ("awaiting-go", {RUNNING_LABEL}, {AWAITING_GO_LABEL}),
            ("superseded", {READY_LABEL, RUNNING_LABEL}, set()),
            ("delivered", {READY_LABEL, RUNNING_LABEL}, set()),
            ("delivered", {READY_LABEL}, set()),
            ("delivered", {READY_LABEL, BLOCKED_LABEL}, set()),
            ("rejected", {RUNNING_LABEL}, {REJECTED_LABEL}),
        ):
            with self.subTest(state=state, labels=labels):
                fake = FakeBoundary(draft_pr=state == "delivered")
                fake.labels = set(labels)
                fake.comment = {
                    "id": 101,
                    "user": {"login": "controller-user"},
                    "body": render_worklog(
                        7,
                        attempt=1,
                        state=state,
                        base_revision="b" * 40,
                        invocation_started_at="synthetic-time",
                        invocation_finished_at="synthetic-time",
                        process_outcome="terminal",
                        artifact="none",
                        detail="terminal",
                    ),
                }

                self.assertEqual(run_once(self.configuration(), fake), 0)
                self.assertEqual(
                    fake.labels
                    & {
                        READY_LABEL,
                        RUNNING_LABEL,
                        BLOCKED_LABEL,
                        QUESTION_LABEL,
                        AWAITING_GO_LABEL,
                        REJECTED_LABEL,
                    },
                    expected,
                )


if __name__ == "__main__":
    unittest.main()
