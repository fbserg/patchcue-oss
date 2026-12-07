from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

import tomllib

from patchcue import (
    Configuration,
    OperatorConfiguration,
    RegisteredRepository,
    build_status_report,
    cleanup_runtime,
    configuration_from_toml,
    doctor,
    dry_run,
    repository_runner,
    run_reviewer_command,
)
from tests.fakes import FakeBoundary, run_all


class RepositoryBoundary:
    """Routes fake CLI calls to the most recently selected synthetic repository."""

    def __init__(self, first: FakeBoundary, second: FakeBoundary) -> None:
        self.boundaries = {"synthetic/first": first, "synthetic/second": second}
        self.current = first

    def __call__(self, argv: tuple[str, ...], cwd: Path | None = None):
        if argv[:3] == ("gh", "api", "graphql"):
            name = next(arg for arg in argv if arg.startswith("name="))
            self.current = self.boundaries["synthetic/" + name.removeprefix("name=")]
        elif "--repo" in argv:
            self.current = self.boundaries[argv[argv.index("--repo") + 1]]
        elif "repos/synthetic/" in " ".join(argv):
            self.current = self.boundaries[
                "synthetic/first" if "first" in " ".join(argv) else "synthetic/second"
            ]
        return self.current(argv, cwd)

    def run_reviewer(
        self, argv: tuple[str, ...], review_input: str, cwd: Path, timeout: int
    ) -> subprocess.CompletedProcess[str]:
        return self.current.run_reviewer(argv, review_input, cwd, timeout)


class OperatorTests(unittest.TestCase):
    def config(self, directory: Path) -> OperatorConfiguration:
        runtime = directory / "runtime"
        runtime.mkdir()
        repositories = []
        for order, identity in enumerate(("synthetic/first", "synthetic/second")):
            checkout = directory / identity.replace("/", "-")
            checkout.mkdir()
            (checkout / ".git").mkdir()
            (checkout / "AGENTS.md").write_text("synthetic workflow")
            repositories.append(
                RegisteredRepository(
                    checkout,
                    Configuration(
                        identity,
                        frozenset({"trusted-user"}),
                        "patchcue:ready",
                        ("worker",),
                    ),
                    order,
                )
            )
        return OperatorConfiguration(tuple(repositories), runtime, 60)

    def test_run_all_is_ordered_and_invokes_one_worker_globally(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            config = self.config(Path(temporary))
            first = FakeBoundary()
            second = FakeBoundary()
            boundary = RepositoryBoundary(first, second)

            self.assertEqual(run_all(config, boundary), 0)

            self.assertEqual(len(first.worker_calls), 1)
            self.assertEqual(second.worker_calls, [])
            self.assertEqual(run_all(config, boundary), 0)
            self.assertEqual(len(second.worker_calls), 1)

    def test_run_all_stops_after_nonzero_reconciliation(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            config = self.config(Path(temporary))
            first = FakeBoundary(draft_pr=False)
            first.labels = {"patchcue:running"}
            from patchcue import render_worklog

            first.comment = {
                "id": 101,
                "user": {"login": "controller-user"},
                "body": render_worklog(
                    7,
                    attempt=2,
                    state="running",
                    base_revision="b" * 40,
                    invocation_started_at="synthetic-time",
                    invocation_finished_at="pending",
                    process_outcome="pending",
                    artifact="none",
                    detail="pending",
                ),
            }
            second = FakeBoundary()

            self.assertEqual(run_all(config, RepositoryBoundary(first, second)), 0)

        self.assertEqual(second.worker_calls, [])

    def test_dry_run_and_status_are_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            config = self.config(Path(temporary))
            first = FakeBoundary(author="untrusted-user")
            second = FakeBoundary()
            boundary = RepositoryBoundary(first, second)

            self.assertEqual(
                dry_run(config, boundary),
                "synthetic/second#7: oldest trusted ready issue",
            )
            report = build_status_report(config, boundary).text

            self.assertIn("synthetic/first", report)
            self.assertIn("synthetic/second", report)
            self.assertEqual(first.mutations + second.mutations, [])
            self.assertEqual(first.worker_calls + second.worker_calls, [])
            self.assertFalse(
                (config.runtime_directory / "patchcue.run-all.lock").exists()
            )

    def test_status_discovers_terminal_labels_and_linked_prs_independently(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            config = self.config(Path(temporary))
            first = FakeBoundary(draft_pr=True, existing_draft_pr=True)
            first.labels = {"patchcue:blocked"}
            second = FakeBoundary(draft_pr=True, existing_draft_pr=True)
            boundary = RepositoryBoundary(first, second)

            report = build_status_report(config, boundary).text

        self.assertIn("patchcue:blocked=7", report)
        self.assertIn("linked-draft-pr=7", report)

    def test_doctor_reports_missing_executable_and_authentication(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            config = self.config(Path(temporary))
            fake = FakeBoundary()

            def failing_auth(
                argv: tuple[str, ...], cwd: Path | None = None
            ) -> subprocess.CompletedProcess[str]:
                if argv == ("gh", "auth", "status"):
                    return subprocess.CompletedProcess(
                        argv, 1, "", "synthetic auth failure"
                    )
                return fake(argv, cwd)

            for found in (None, "/usr/bin/synthetic"):
                with patch("patchcue.shutil.which", return_value=found):
                    failures = doctor(config, failing_auth)
                self.assertEqual(
                    any(f.startswith("missing executable: gh. ") for f in failures),
                    found is None,
                )
                self.assertEqual(
                    "GitHub authentication failed. Run: gh auth login" in failures,
                    found is not None,
                )

    def test_runtime_cleanup_refuses_an_active_lock_and_preserves_it(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            config = self.config(Path(temporary))
            lock = config.runtime_directory / "patchcue.run-all.lock"
            descriptor = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
            import fcntl

            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                with self.assertRaisesRegex(RuntimeError, "active"):
                    cleanup_runtime(config)
                self.assertTrue(lock.exists())
            finally:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
                os.close(descriptor)

    def test_runtime_status_does_not_create_an_absent_runtime_path(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            config = self.config(Path(temporary))
            shutil.rmtree(config.runtime_directory)

            from patchcue import runtime_status

            self.assertEqual(runtime_status(config), "idle")
            self.assertFalse(config.runtime_directory.exists())

    def test_runtime_cleanup_refuses_after_controller_kill_while_worker_lives(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            config = self.config(Path(temporary))
            lock = config.runtime_directory / "patchcue.run-all.lock"
            program = """import subprocess, sys, time
from pathlib import Path
from patchcue import _held_lock_descriptors, process_lock
with process_lock(Path(sys.argv[1])):
    subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(3)'], pass_fds=tuple(_held_lock_descriptors))
    print('ready', flush=True)
    time.sleep(30)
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
            with self.assertRaisesRegex(RuntimeError, "active"):
                cleanup_runtime(config)
            self.assertTrue(lock.exists())

    def test_registered_runner_uses_checkout_and_configured_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            checkout = Path(temporary)
            captured: dict[str, object] = {}
            module = __import__("patchcue")
            original = module.subprocess.run

            def fake_run(
                *args: object, **kwargs: object
            ) -> subprocess.CompletedProcess[str]:
                captured.update(kwargs)
                return subprocess.CompletedProcess(args[0], 0, "", "")

            module.subprocess.run = fake_run
            try:
                repository_runner(checkout, 42)(("synthetic-command",))
            finally:
                module.subprocess.run = original
            self.assertEqual(captured["cwd"], checkout)
            self.assertEqual(captured["timeout"], 42)

    def test_reviewer_runner_uses_stdin_temp_cwd_and_own_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            cwd = Path(temporary)
            captured: dict[str, object] = {}
            module = __import__("patchcue")
            original = module.subprocess.run

            def fake_run(
                *args: object, **kwargs: object
            ) -> subprocess.CompletedProcess[str]:
                captured.update(kwargs)
                return subprocess.CompletedProcess(args[0], 0, "VERDICT: proceed", "")

            module.subprocess.run = fake_run
            try:
                run_reviewer_command(("reviewer",), "rubric and diff", cwd, 17)
            finally:
                module.subprocess.run = original

        self.assertEqual(captured["input"], "rubric and diff")
        self.assertEqual(captured["cwd"], cwd)
        self.assertEqual(captured["timeout"], 17)

    def test_example_uses_the_verified_codex_invocation(self) -> None:
        example_path = Path("tests/fixtures/full.toml")
        example = tomllib.loads(example_path.read_text())
        loaded = configuration_from_toml(example_path)

        self.assertIsNone(loaded.repositories[0].configuration.start_command)
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "operator.toml"
            path.write_text(example_path.read_text().replace(
                '# start_command = ["/absolute/path/to/notify-started"]',
                'start_command = ["/absolute/path/to/notify-started"]',
            ))
            self.assertEqual(configuration_from_toml(path).repositories[0].configuration.start_command,
                             ("/absolute/path/to/notify-started",))
            path.write_text(path.read_text().replace(
                'start_command = ["/absolute/path/to/notify-started"]', 'start_command = []',
            ))
            with self.assertRaisesRegex(RuntimeError, "invalid start_command"):
                configuration_from_toml(path)

        self.assertEqual(example["operator"]["worker"], "codex")
        self.assertEqual(
            example["operator"]["worker_commands"]["codex"],
            [
                "codex",
                "exec",
                "--approve-for-me",
                "-c",
                "sandbox_workspace_write.network_access=true",
            ],
        )
        self.assertEqual(
            loaded.repositories[0].configuration.worker_command,
            tuple(example["operator"]["worker_commands"]["codex"]),
        )
        self.assertEqual(example["operator"]["parked_age_days"], 3)
        self.assertEqual(example["operator"]["review_timeout_seconds"], 600)
        self.assertEqual(
            example["operator"]["reviewer_command"],
            ["claude", "-p", "--model", "sonnet"],
        )
        self.assertEqual(
            example["repositories"][0]["gate_surfaces"],
            ["migrations/**", "config/access/**"],
        )
        self.assertFalse(example["repositories"][0]["auto_approve_gates"])
        self.assertEqual(loaded.parked_age_days, 3)
        self.assertEqual(
            loaded.repositories[0].configuration.reviewer_command,
            ("claude", "-p", "--model", "sonnet"),
        )
        self.assertEqual(
            loaded.repositories[0].configuration.review_timeout_seconds,
            600,
        )
        self.assertEqual(
            loaded.repositories[0].configuration.gate_surfaces,
            ("migrations/**", "config/access/**"),
        )
        self.assertFalse(loaded.repositories[0].configuration.auto_approve_gates)
        self.assertFalse(hasattr(loaded, "worktree_parent"))
        with tempfile.TemporaryDirectory() as temporary:
            empty_gates = Path(temporary) / "operator.toml"
            empty_gates.write_text(
                example_path.read_text().replace(
                    'gate_surfaces = ["migrations/**", "config/access/**"]',
                    "gate_surfaces = []",
                )
            )
            empty = configuration_from_toml(empty_gates)
        self.assertEqual(empty.repositories[0].configuration.gate_surfaces, ())

    def test_worker_toggle_selects_the_command(self) -> None:
        source = Path("tests/fixtures/full.toml").read_text()
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "operator.toml"
            path.write_text(
                source.replace('worker = "codex"', 'worker = "claude"').replace(
                    "polling_order = 20", 'worker = "codex"\npolling_order = 20'
                )
            )
            loaded = configuration_from_toml(path)
        first, second = (item.configuration for item in loaded.repositories)
        self.assertEqual(first.worker_command[:2], ("claude", "-p"))
        self.assertIn("--dangerously-skip-permissions", first.worker_command)
        self.assertEqual(second.worker_command[:2], ("codex", "exec"))

    def test_empty_commands_keep_their_specific_configuration_errors(self) -> None:
        source = Path("tests/fixtures/full.toml").read_text()
        cases = (
            (
                'reviewer_command = ["claude", "-p", "--model", "sonnet"]',
                "reviewer_command = []",
                "invalid operator configuration: reviewer_command must be a non-empty string array",
            ),
            (
                "polling_order = 10",
                'worker = "gemini"\npolling_order = 10',
                "repository #1 worker must name one of worker_commands",
            ),
            (
                'worker = "codex"',
                'worker = "gemini"',
                "worker must name one of worker_commands",
            ),
            (
                "polling_order = 10",
                "reviewer_command = []\npolling_order = 10",
                "invalid reviewer_command",
            ),
        )
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "operator.toml"
            for target, replacement, expected in cases:
                with self.subTest(expected=expected):
                    path.write_text(source.replace(target, replacement, 1))
                    with self.assertRaisesRegex(RuntimeError, expected):
                        configuration_from_toml(path)


if __name__ == "__main__":
    unittest.main()
