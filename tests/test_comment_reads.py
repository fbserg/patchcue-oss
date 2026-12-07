from __future__ import annotations

import subprocess
import unittest
from collections.abc import Sequence
from pathlib import Path
from unittest.mock import patch

from patchcue import READY_LABEL, Configuration, comment_login, find_worklog, issue_comments
from tests.fakes import FakeBoundary, run_once


class CommentLoginTests(unittest.TestCase):
    def test_deleted_account_has_no_login(self) -> None:
        self.assertIsNone(comment_login({"user": None, "body": "x"}))
        self.assertEqual(comment_login({"user": {"login": "someone"}}), "someone")


class CommentReadBoundary(FakeBoundary):
    """Inject failures only into comments GETs, never into mutations or workers."""

    def __init__(self, statuses: list[int]) -> None:
        super().__init__()
        self.statuses = list(statuses)
        self.comment_reads = 0

    def __call__(
        self, argv: Sequence[str], cwd: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        call = tuple(argv)
        if call == (
            "gh",
            "api",
            "--paginate",
            "repos/synthetic/repository/issues/7/comments",
        ):
            self.comment_reads += 1
            if self.statuses:
                self.calls.append(call)
                status = self.statuses.pop(0)
                return self.completed(
                    call, returncode=1, stderr=f"gh: failure (HTTP {status})"
                )
        return super().__call__(argv, cwd)


class CommentReadTests(unittest.TestCase):
    def configuration(self) -> Configuration:
        return Configuration(
            "synthetic/repository",
            frozenset({"trusted-user"}),
            READY_LABEL,
            ("worker",),
        )

    @patch("patchcue.time.sleep")
    def test_each_recoverable_status_retries_shared_read_once(self, sleep) -> None:
        for status in (404, 502, 503, 504):
            for lookup in (issue_comments, find_worklog):
                with self.subTest(status=status, lookup=lookup.__name__):
                    fake = CommentReadBoundary([status])
                    lookup(self.configuration(), 7, fake)
                    self.assertEqual(fake.comment_reads, 2)
                    self.assertEqual(fake.mutations, [])
        self.assertEqual(sleep.call_count, 8)
        sleep.assert_called_with(1)

    @patch("patchcue.time.sleep")
    def test_persistent_failure_is_loud_and_has_endpoint(self, sleep) -> None:
        fake = CommentReadBoundary([404, 404, 404])
        with self.assertRaisesRegex(
            RuntimeError, r"repos/synthetic/repository/issues/7/comments.*HTTP 404"
        ):
            find_worklog(self.configuration(), 7, fake)
        self.assertEqual(fake.comment_reads, 2)
        self.assertEqual(fake.mutations, [])
        sleep.assert_called_once_with(1)

    @patch("patchcue.time.sleep")
    def test_permission_and_rate_limit_errors_do_not_retry(self, sleep) -> None:
        for status in (401, 403, 429):
            with self.subTest(status=status):
                fake = CommentReadBoundary([status])
                with self.assertRaisesRegex(RuntimeError, f"HTTP {status}"):
                    issue_comments(self.configuration(), 7, fake)
                self.assertEqual(fake.comment_reads, 1)
        sleep.assert_not_called()

    @patch("patchcue.time.sleep")
    def test_fake_lifecycle_recovers_without_duplicate_worker_or_pr(
        self, sleep
    ) -> None:
        fake = CommentReadBoundary([404])
        self.assertEqual(run_once(self.configuration(), fake), 0)
        self.assertEqual(run_once(self.configuration(), fake), 0)
        self.assertEqual(len(fake.worker_calls), 1)
        self.assertEqual(fake.created_pull_requests, ["urn:patchcue:pull:9"])
        self.assertIn("- State: delivered", fake.worklog)
        sleep.assert_called_once_with(1)

    @patch("patchcue.time.sleep")
    def test_fake_lifecycle_stops_before_mutations_on_persistent_failure(
        self, sleep
    ) -> None:
        fake = CommentReadBoundary([504, 504])
        with self.assertRaisesRegex(RuntimeError, "HTTP 504"):
            run_once(self.configuration(), fake)
        self.assertEqual(fake.worker_calls, [])
        self.assertEqual(fake.created_pull_requests, [])
        self.assertEqual(fake.mutations, [])
        self.assertEqual(fake.comment_reads, 2)
