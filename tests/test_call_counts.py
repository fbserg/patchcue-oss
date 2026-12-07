from __future__ import annotations

import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

from patchcue import (
    READY_LABEL,
    Configuration,
    OperatorConfiguration,
    RegisteredRepository,
    build_status_report,
    desired_controller_labels,
    dry_run,
)
from tests.fakes import FakeBoundary, run_once
from tests.multi import AUTHOR, STATES, MultiIssueBoundary


class OperatorReadCallTests(unittest.TestCase):
    def operator(self, root: Path) -> OperatorConfiguration:
        config = Configuration("synthetic/repository", frozenset({AUTHOR}), READY_LABEL, ("worker",))
        return OperatorConfiguration((RegisteredRepository(root, config, 0),), root, 60, 3)

    def test_dry_run_and_status_look_up_the_controller_once(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            operator = self.operator(Path(directory))
            fake = MultiIssueBoundary(stateful=20)

            dry_run(operator, fake)
            self.assertEqual(len(fake.calls_matching("gh", "api", "user")), 1)

            fake.calls.clear()
            build_status_report(operator, fake, current_time=datetime(2026, 1, 2, tzinfo=UTC))
            self.assertEqual(len(fake.calls_matching("gh", "api", "user")), 1)

    def test_status_looks_up_pull_requests_only_for_states_that_can_have_one(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            fake = MultiIssueBoundary(stateful=20)

            build_status_report(
                self.operator(Path(directory)), fake, current_time=datetime(2026, 1, 2, tzinfo=UTC)
            )

        looked_up = sorted(int(c[3]) for c in fake.calls_matching("gh", "issue", "view"))
        # rejected, landed and blocked issues of the 20
        self.assertEqual(looked_up, [102, 104, 105, 108, 110, 111, 114, 116, 117])


class IdlePollCallTests(unittest.TestCase):
    config = Configuration("synthetic/repository", frozenset({AUTHOR}), READY_LABEL, ("worker",))

    def idle_boundary(self, stateful: int) -> MultiIssueBoundary:
        fake = MultiIssueBoundary(stateful=stateful)
        for number, issue in fake.issues.items():
            state = STATES[(number - 100) % len(STATES)][0]
            issue["labels"] = set(desired_controller_labels(state))
        return fake

    def poll(self, fake: MultiIssueBoundary) -> None:
        with tempfile.TemporaryDirectory() as directory:
            run_once(self.config, fake, lock_path=Path(directory) / "lock", sleep=fake.sleep)

    def test_idle_poll_reads_comments_in_one_query_per_fifty_issues(self) -> None:
        # labels, identity, issue list, then one comment query per 50 open issues.
        # Before batching the same polls cost 3, 23 and 43 calls.
        for stateful, expected in ((0, 3), (20, 4), (40, 4), (120, 6)):
            with self.subTest(stateful=stateful):
                fake = self.idle_boundary(stateful)

                self.poll(fake)

                self.assertEqual(len(fake.calls), expected)
                self.assertEqual(fake.mutations, [])
                self.assertEqual([c for c in fake.calls if c[-1].endswith("/comments")], [])

    def test_a_thread_longer_than_the_query_returns_is_read_on_its_own(self) -> None:
        fake = self.idle_boundary(3)
        thread = fake.issues[101]["comments"]
        worklog = thread.pop()
        for _ in range(100):
            fake.add_comment(101, "chatter")
        thread.append(worklog)
        # Drop a label the worklog state requires: only the worklog can say it is missing.
        fake.issues[101]["labels"].clear()

        self.poll(fake)

        self.assertIn("patchcue:question", fake.issues[101]["labels"])
        self.assertEqual(
            [c for c in fake.calls if c[-1].endswith("/issues/100/comments")], []
        )

    def test_a_worklog_from_another_author_is_ignored_in_the_batch(self) -> None:
        fake = self.idle_boundary(1)
        fake.issues[100]["comments"][0]["user"] = {"login": "someone-else"}
        fake.issues[100]["labels"].clear()

        self.poll(fake)

        self.assertEqual(fake.mutations, [])


class LifecycleReadTests(unittest.TestCase):
    def test_a_full_lifecycle_reads_the_issue_thread_three_times(self) -> None:
        config = Configuration("synthetic/repository", frozenset({AUTHOR}), READY_LABEL, ("worker",))
        fake = FakeBoundary()

        with tempfile.TemporaryDirectory() as directory:
            run_once(config, fake, lock_path=Path(directory) / "lock", sleep=fake.sleep)

        self.assertIn("- State: delivered", fake.worklog)
        reads = [c for c in fake.calls if c[-1].endswith("/issues/7/comments") and "--paginate" in c]
        # claim scan, post-worker outcome read, review pass. The durable pass
        # reads the thread through the batched query.
        self.assertEqual(len(reads), 3)
        self.assertEqual(len([c for c in fake.calls if c[:3] == ("gh", "api", "graphql")]), 1)


if __name__ == "__main__":
    unittest.main()
