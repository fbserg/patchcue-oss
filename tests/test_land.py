from __future__ import annotations

import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

from patchcue import (
    BLOCKED_LABEL,
    LANDED_LABEL,
    READY_LABEL,
    Configuration,
    configuration_from_toml,
    desired_controller_labels,
)
from tests.fakes import FakeBoundary, run_once

LAND = ("land-cmd", "--ship")


def done(returncode: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(LAND, returncode, stdout, stderr)


class LandStepTests(unittest.TestCase):
    def configuration(self, *, land: bool = True) -> Configuration:
        return Configuration(
            "synthetic/repository",
            frozenset({"trusted-user"}),
            READY_LABEL,
            ("worker",),
            land_command=LAND if land else None,
            land_timeout_seconds=123,
        )

    def test_exit_zero_lands_with_the_exact_call_contract(self) -> None:
        fake = FakeBoundary()
        fake.land_results = [done(0, "merging\nreleased abc123\n\n")]

        self.assertEqual(run_once(self.configuration(), fake), 0)

        [(argv, cwd, timeout)] = fake.land_calls
        self.assertEqual(argv, (*LAND, "7", "9", fake.head_sha))
        self.assertEqual(timeout, 123)
        self.assertEqual(cwd, Path("/synthetic/patchcue-runs/synthetic-repository"))
        self.assertIn("- State: landed", fake.worklog)
        self.assertIn("Landed: released abc123", fake.worklog)
        self.assertEqual(fake.labels, {LANDED_LABEL})
        self.assertEqual(fake.live_worktrees, set())

    def test_exit_three_blocks_like_any_other_failure(self) -> None:
        fake = FakeBoundary()
        fake.land_results = [done(3, "touches money\nneeds review\n")]

        self.assertEqual(run_once(self.configuration(), fake), 1)

        fake.assert_blocked()
        self.assertIn("exited with status 3", fake.worklog)

    def test_other_exit_blocks_with_output_tails(self) -> None:
        fake = FakeBoundary()
        out = "\n".join(f"out{n}" for n in range(30))
        fake.land_results = [done(1, out, "boom\n")]

        self.assertEqual(run_once(self.configuration(), fake), 1)

        fake.assert_blocked()
        self.assertIn("status 1", fake.worklog)
        self.assertIn("out29", fake.worklog)
        self.assertNotIn("out9\n", fake.worklog)
        self.assertIn("boom", fake.worklog)

    def test_timeout_blocks(self) -> None:
        fake = FakeBoundary()
        fake.land_timeout = True

        self.assertEqual(run_once(self.configuration(), fake), 1)

        fake.assert_blocked()
        self.assertIn("land_timeout_seconds=123", fake.worklog)
        self.assertEqual(fake.live_worktrees, set())

    def test_rerun_after_a_crash_lands_again_without_a_second_review(self) -> None:
        fake = FakeBoundary()
        fake.land_results = [KeyboardInterrupt(), done(0, "already merged\n")]

        with self.assertRaises(KeyboardInterrupt):
            run_once(self.configuration(), fake)
        self.assertIn("- State: awaiting-review", fake.worklog)
        self.assertEqual(len(fake.reviewer_calls), 1)

        self.assertEqual(run_once(self.configuration(), fake), 0)

        self.assertEqual(len(fake.reviewer_calls), 1)
        self.assertEqual(len(fake.land_calls), 2)
        self.assertEqual(fake.land_calls[0][0], fake.land_calls[1][0])
        self.assertIn("- State: landed", fake.worklog)
        self.assertIn("Landed: already merged", fake.worklog)

    def test_no_land_command_keeps_delivered(self) -> None:
        fake = FakeBoundary()

        self.assertEqual(run_once(self.configuration(land=False), fake), 0)

        self.assertEqual(fake.land_calls, [])
        self.assertIn("- State: delivered", fake.worklog)
        self.assertEqual(fake.labels, set())

    def test_crash_after_merge_reruns_the_land_command_and_lands(self) -> None:
        fake = FakeBoundary()
        fake.land_results = [KeyboardInterrupt(), done(0, "reply posted\n")]

        with self.assertRaises(KeyboardInterrupt):
            run_once(self.configuration(), fake)
        # The land command merged the PR before the controller died.
        fake.pull_requests[9].update(state="MERGED", mergedAt="2026-01-02T00:00:00Z")

        self.assertEqual(run_once(self.configuration(), fake), 0)

        self.assertEqual(len(fake.land_calls), 2)
        self.assertEqual(len(fake.reviewer_calls), 1)
        self.assertIn("- State: landed", fake.worklog)
        self.assertIn("Landed: reply posted", fake.worklog)

    def test_merged_pr_without_land_command_is_delivered(self) -> None:
        fake = FakeBoundary()

        self.assertEqual(
            run_once(
                self.configuration(land=False), fake, checkpoint=fake.merge_after_outcome
            ),
            0,
        )

        self.assertEqual(fake.land_calls, [])
        self.assertIn("- State: delivered", fake.worklog)

    def test_rejected_review_never_lands(self) -> None:
        fake = FakeBoundary(
            reviewer_output="VERDICT: reject\nFINDINGS:\n- RULE 1: no tests."
        )
        fake.land_results = []

        run_once(self.configuration(), fake)

        self.assertEqual(fake.land_calls, [])

    def test_review_packet_carries_the_ask(self) -> None:
        fake = FakeBoundary(
            issue_title="Roll up the items", issue_body="Please roll up the list"
        )
        fake.add_issue_comment("unrelated chatter", author="alice")
        fake.land_results = [done(0, "ok")]

        run_once(self.configuration(), fake)

        packet = fake.reviewer_inputs[0]
        self.assertIn("Roll up the items", packet)
        self.assertIn("Please roll up the list", packet)
        self.assertNotIn("unrelated chatter", packet)
        self.assertIn("1. Does not do what the plan said.", packet)
        self.assertIn("3. Unsafe or unrelated content.", packet)

    def test_label_set_includes_landed(self) -> None:
        config = self.configuration()
        self.assertEqual(desired_controller_labels("landed"), {LANDED_LABEL})
        fake = FakeBoundary()
        fake.land_results = [done(0, "ok")]
        fake.available_labels -= {LANDED_LABEL}
        run_once(config, fake)
        self.assertIn(LANDED_LABEL, fake.created_labels)
        self.assertNotIn(BLOCKED_LABEL, fake.labels)


class LandConfigurationTests(unittest.TestCase):
    def load(self, extra: str) -> Configuration:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "patchcue.toml"
            path.write_text(
                textwrap.dedent(
                    """\
                    [operator]
                    timeout_seconds = 60
                    runtime_directory = "/tmp/patchcue-test-runtime"
                    worker_commands = { codex = ["codex", "exec"] }
                    worker = "codex"

                    [[repositories]]
                    repository = "synthetic/repository"
                    path = "/tmp/synthetic.git"
                    allowed_authors = ["trusted-user"]
                    polling_order = 0
                    """
                )
                + extra
            )
            return configuration_from_toml(path).repositories[0].configuration

    def test_defaults_leave_land_off(self) -> None:
        config = self.load("")
        self.assertIsNone(config.land_command)
        self.assertEqual(config.land_timeout_seconds, 5400)

    def test_values_parse(self) -> None:
        config = self.load('land_command = ["scripts/land.sh", "--x"]\nland_timeout_seconds = 60\n')
        self.assertEqual(config.land_command, ("scripts/land.sh", "--x"))
        self.assertEqual(config.land_timeout_seconds, 60)

    def test_invalid_values_fail(self) -> None:
        for extra in (
            'land_command = "scripts/land.sh"\n',
            "land_command = []\n",
            "land_timeout_seconds = 0\n",
            'land_timeout_seconds = "5"\n',
        ):
            with self.subTest(extra=extra), self.assertRaises(RuntimeError):
                self.load(extra)


if __name__ == "__main__":
    unittest.main()
