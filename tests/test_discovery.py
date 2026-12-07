from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from collections.abc import Sequence
from pathlib import Path

from patchcue import (
    AWAITING_GO_LABEL,
    BLOCKED_LABEL,
    GO_LABEL,
    LANDED_LABEL,
    QUESTION_LABEL,
    READY_LABEL,
    REJECTED_LABEL,
    RUNNING_LABEL,
    Configuration,
    discover_issue,
    discover_open_issues,
    render_worklog,
)
from tests.fakes import FakeBoundary, graphql_comment_batch, run_once

MANAGED_TEST_LABELS = {
    READY_LABEL,
    RUNNING_LABEL,
    BLOCKED_LABEL,
    QUESTION_LABEL,
    AWAITING_GO_LABEL,
    GO_LABEL,
    REJECTED_LABEL,
    LANDED_LABEL,
}


class DiscoveryBoundary:
    def __init__(self, issues: list[dict[str, object]]) -> None:
        self.issues = issues
        self.available_labels = set(MANAGED_TEST_LABELS)
        self.calls: list[tuple[str, ...]] = []

    def __call__(
        self, argv: Sequence[str], cwd: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        call = tuple(argv)
        self.calls.append(call)
        if call == ("gh", "api", "user"):
            return self.completed(call, {"login": "controller-user"})
        if call[:3] == ("gh", "label", "create"):
            self.available_labels.add(call[3])
            return self.completed(call, None)
        if call[:4] == ("gh", "api", "--paginate", "--slurp"):
            endpoint = call[-1]
            if endpoint.endswith("/issues?state=open&per_page=100"):
                return self.completed(call, [self.issues[:100], self.issues[100:]])
            if endpoint.endswith("/labels?per_page=100"):
                labels = [{"name": label} for label in sorted(self.available_labels)]
                return self.completed(call, [labels])
        if call[:3] == ("gh", "api", "graphql"):
            return graphql_comment_batch(call, {item["number"]: [] for item in self.issues})
        if call[:3] == ("gh", "api", "--paginate") and call[-1].endswith("/comments"):
            return self.completed(call, [])
        return subprocess.CompletedProcess(call, 2, "", "unknown synthetic argv")

    @staticmethod
    def completed(
        call: tuple[str, ...], payload: object
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(call, 0, json.dumps(payload), "")


def issue_payload(
    number: int,
    *,
    author: str = "trusted-user",
    labels: Sequence[str] = (),
) -> dict[str, object]:
    return {
        "number": number,
        "user": {"login": author},
        "created_at": f"2026-01-{number % 28 + 1:02d}T00:00:00Z",
        "labels": [{"name": label} for label in labels],
    }


class DiscoveryTests(unittest.TestCase):
    def config(self) -> Configuration:
        return Configuration(
            "synthetic/repository",
            frozenset({"trusted-user"}),
            READY_LABEL,
            ("worker",),
        )

    def test_issue_from_a_deleted_account_is_listed_but_never_trusted(self) -> None:
        deleted = issue_payload(3, labels=(READY_LABEL,))
        deleted["user"] = None
        fake = DiscoveryBoundary([deleted, issue_payload(4, labels=(READY_LABEL,))])

        snapshot = discover_open_issues(self.config(), fake)
        selected = discover_issue(self.config(), READY_LABEL, fake, issues=snapshot)

        self.assertEqual([issue.number for issue in snapshot], [3, 4])
        self.assertIsNone(snapshot[0].author)
        self.assertEqual(selected.number, 4)

    def test_complete_paginated_snapshot_selects_oldest_eligible_issue(self) -> None:
        issues = [
            issue_payload(number, labels=(READY_LABEL,)) for number in range(144, 0, -1)
        ]
        issues[143]["created_at"] = "2020-01-01T00:00:00Z"
        pull_request = issue_payload(500, labels=(READY_LABEL,))
        pull_request["pull_request"] = {"url": "urn:synthetic:pull:500"}
        issues.insert(100, pull_request)
        fake = DiscoveryBoundary(issues)

        snapshot = discover_open_issues(self.config(), fake)
        selected = discover_issue(
            self.config(), READY_LABEL, fake, issues=snapshot, exclude=RUNNING_LABEL
        )

        self.assertEqual(len(snapshot), 144)
        self.assertIsNotNone(selected)
        self.assertEqual(selected.number, 1)
        self.assertEqual(
            sum(
                "--paginate" in call and call[-1].endswith("per_page=100")
                for call in fake.calls
            ),
            1,
        )

    def test_poll_request_count_is_one_identity_plus_one_snapshot_and_batched_comments(
        self,
    ) -> None:
        for issue_count in (0, 10, 50, 100):
            with self.subTest(issue_count=issue_count):
                fake = DiscoveryBoundary(
                    [issue_payload(number) for number in range(1, issue_count + 1)]
                )

                with tempfile.TemporaryDirectory() as temporary:
                    lock_path = Path(temporary) / "poll.lock"
                    self.assertEqual(run_once(self.config(), fake, lock_path), 0)

                # labels, identity, issue list, and one comment query per 50 issues
                self.assertEqual(len(fake.calls), 3 + -(-issue_count // 50))
                self.assertEqual(fake.calls.count(("gh", "api", "user")), 1)
                self.assertFalse(
                    any(call[:3] == ("gh", "label", "create") for call in fake.calls)
                )

    def test_bootstrap_creates_only_missing_labels_without_force(self) -> None:
        fake = DiscoveryBoundary([])
        fake.available_labels.remove(REJECTED_LABEL)

        with tempfile.TemporaryDirectory() as temporary:
            lock_path = Path(temporary) / "poll.lock"
            self.assertEqual(run_once(self.config(), fake, lock_path), 0)

        creates = [call for call in fake.calls if call[:3] == ("gh", "label", "create")]
        self.assertEqual([call[3] for call in creates], [REJECTED_LABEL])
        self.assertNotIn("--force", creates[0])

    def test_missing_state_label_does_not_hide_worklog_recovery(self) -> None:
        fake = FakeBoundary()
        fake.labels.clear()
        fake.comment = {
            "id": 100,
            "user": {"login": "controller-user"},
            "body": render_worklog(
                fake.issue_number,
                attempt=1,
                state="blocked",
                base_revision="a" * 40,
                invocation_started_at="2026-01-01T00:00:00+00:00",
                invocation_finished_at="2026-01-01T00:01:00+00:00",
                process_outcome="Worker exited with status 1.",
                artifact="none",
                detail="Synthetic blocked state.",
            ),
        }

        with tempfile.TemporaryDirectory() as temporary:
            lock_path = Path(temporary) / "poll.lock"
            self.assertEqual(run_once(self.config(), fake, lock_path), 0)

        self.assertIn(BLOCKED_LABEL, fake.labels)
        self.assertEqual(len(fake.worker_calls), 0)


if __name__ == "__main__":
    unittest.main()
