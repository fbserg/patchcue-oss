from __future__ import annotations

import unittest
from dataclasses import replace

from patchcue import (
    BLOCKED_LABEL,
    READY_LABEL,
    RUNNING_LABEL,
    Configuration,
)
from tests.fakes import FakeBoundary, run_once


class OneShotEndToEndTests(unittest.TestCase):
    def test_start_notice_precedes_worker_and_terminal_rerun_is_quiet(self) -> None:
        fake = FakeBoundary()
        notices = []
        def boundary(argv, cwd=None):
            if argv[0] == "notify-started":
                self.assertIn("- State: running", fake.worklog)
                self.assertIn(RUNNING_LABEL, fake.labels)
                self.assertEqual(fake.worker_calls, [])
                notices.append(tuple(argv))
                return fake.completed(tuple(argv))
            return fake(argv, cwd=cwd)
        config = replace(self.configuration(), start_command=("notify-started",))
        self.assertEqual(run_once(config, boundary, reviewer_runner=fake.run_reviewer), 0)
        self.assertEqual(run_once(config, boundary, reviewer_runner=fake.run_reviewer), 0)
        self.assertEqual(notices, [("notify-started", "test/repo", "7")])
        self.assertEqual(len(fake.worker_calls), 1)

    def test_failed_start_notice_blocks_before_worker(self) -> None:
        fake = FakeBoundary()
        def boundary(argv, cwd=None):
            if argv[0] == "notify-started":
                return fake.completed(tuple(argv), returncode=1, stderr="notice unavailable")
            return fake(argv, cwd=cwd)
        config = replace(self.configuration(), start_command=("notify-started",))
        self.assertEqual(run_once(config, boundary), 1)
        self.assertEqual(fake.worker_calls, [])
        fake.assert_blocked()
        self.assertIn("notice unavailable", fake.worklog)

    def configuration(self) -> Configuration:
        return Configuration(
            repository="test/repo",
            allowed_authors=frozenset({"trusted-user"}),
            trigger_label=READY_LABEL,
            worker_command=("codex", "exec", "--full-auto"),
        )

    def test_trusted_ready_issue_reaches_verified_draft_pr(self) -> None:
        fake = FakeBoundary()

        self.assertEqual(run_once(self.configuration(), fake), 0)

        self.assertEqual(len(fake.worker_calls), 1)
        self.assertEqual(fake.worker_calls[0][:3], ("codex", "exec", "--full-auto"))
        self.assertIn("test/repo", fake.worker_calls[0][-1])
        self.assertIn("#7", fake.worker_calls[0][-1])
        self.assertEqual(fake.worklog.count("<!-- patchcue:run v=2 issue=7 -->"), 1)
        self.assertIn("- Attempt: 1", fake.worklog)
        self.assertIn("- State: delivered", fake.worklog)
        self.assertEqual(len(fake.reviewer_calls), 1)
        self.assertIn("urn:patchcue:pull:9", fake.worklog)
        self.assertNotIn(BLOCKED_LABEL, fake.labels)
        self.assertNotIn(RUNNING_LABEL, fake.labels)
        self.assertFalse(
            any(call[:3] == ("gh", "label", "create") for call in fake.mutations)
        )
        self.assertTrue(
            any(
                call[:4] == ("gh", "api", "--method", "POST") for call in fake.mutations
            )
        )
        self.assertTrue(
            any(call[-2:] == ("--add-label", RUNNING_LABEL) for call in fake.mutations)
        )
        self.assertTrue(
            any(call[-2:] == ("--remove-label", READY_LABEL) for call in fake.mutations)
        )

    def test_untrusted_author_has_no_mutations_or_worker_invocations(self) -> None:
        fake = FakeBoundary(author="untrusted-user")

        self.assertEqual(run_once(self.configuration(), fake), 0)

        self.assertTrue(
            all(call[:3] == ("gh", "label", "create") for call in fake.mutations)
        )
        self.assertEqual(fake.worker_calls, [])

    def test_forged_worklog_marker_is_ignored(self) -> None:
        fake = FakeBoundary()
        fake.labels = set()
        fake.comment = {
            "id": 777,
            "user": {"login": "untrusted-user"},
            "body": "<!-- patchcue:run v=1 issue=7 -->\n## PatchCue run",
        }

        self.assertEqual(run_once(self.configuration(), fake), 0)

        self.assertEqual(fake.worker_calls, [])
        self.assertTrue(
            all(call[:3] == ("gh", "label", "create") for call in fake.mutations)
        )

    def test_nonzero_worker_exit_blocks_existing_worklog(self) -> None:
        fake = FakeBoundary(worker_exit=23, draft_pr=False, outcome_comment=None)

        self.assertEqual(run_once(self.configuration(), fake), 1)

        self.assertEqual(len(fake.worker_calls), 1)
        fake.assert_blocked()
        self.assertIn("status 23", fake.worklog)
        self.assertEqual(fake.worklog.count("<!-- patchcue:run"), 1)

    def test_zero_worker_exit_without_verified_draft_pr_blocks(self) -> None:
        fake = FakeBoundary(draft_pr=False)

        self.assertEqual(run_once(self.configuration(), fake, sleep=fake.sleep), 1)

        fake.assert_blocked()
        self.assertIn("no linked open draft pull request", fake.worklog)

    def test_terminal_success_rerun_is_noop(self) -> None:
        fake = FakeBoundary()
        self.assertEqual(run_once(self.configuration(), fake), 0)
        fake.labels.add(READY_LABEL)
        first_calls = list(fake.calls)

        self.assertEqual(run_once(self.configuration(), fake), 0)

        rerun_calls = fake.calls[len(first_calls) :]
        self.assertFalse(
            any(call[:3] == ("gh", "label", "create") for call in rerun_calls)
        )
        self.assertTrue(
            any(call[:3] == ("gh", "api", "--paginate") for call in rerun_calls)
        )
        self.assertEqual(len(fake.worker_calls), 1)
        self.assertEqual(fake.worklog.count("<!-- patchcue:run"), 1)

    def test_terminal_blocked_rerun_is_noop(self) -> None:
        fake = FakeBoundary(worker_exit=1, draft_pr=False, outcome_comment=None)
        self.assertEqual(run_once(self.configuration(), fake), 1)
        first_calls = list(fake.calls)

        self.assertEqual(run_once(self.configuration(), fake), 0)

        rerun_calls = fake.calls[len(first_calls) :]
        self.assertFalse(
            any(call[:3] == ("gh", "label", "create") for call in rerun_calls)
        )
        self.assertTrue(
            any(call[:3] == ("gh", "api", "--paginate") for call in rerun_calls)
        )
        self.assertEqual(len(fake.worker_calls), 1)
        self.assertEqual(fake.worklog.count("<!-- patchcue:run"), 1)

    def test_hostile_issue_text_never_reaches_worker_argv_or_shell(self) -> None:
        hostile = "$(touch /tmp/patchcue-owned); `uname`; && synthetic-command"
        fake = FakeBoundary(issue_body=hostile)

        self.assertEqual(run_once(self.configuration(), fake), 0)

        self.assertEqual(len(fake.worker_calls), 1)
        self.assertFalse(any(hostile in argument for argument in fake.worker_calls[0]))
        self.assertEqual(fake.worker_calls[0][0], "codex")
        self.assertNotIn("sh", fake.worker_calls[0][:1])


if __name__ == "__main__":
    unittest.main()
