from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path

from patchcue import (
    READY_LABEL,
    Configuration,
    OperatorConfiguration,
    RegisteredRepository,
    controller_labels,
    doctor,
    repository_runner,
    run_worktree,
)
from tests.fakes import FakeBoundary, run_once
from tests.test_worker_timeout import TimeoutBoundary


def configuration() -> Configuration:
    return Configuration(
        "synthetic/repository",
        frozenset({"trusted-user"}),
        READY_LABEL,
        ("worker",),
    )


class RunWorktreeBoundaryTests(unittest.TestCase):
    """Every worker invocation runs in its own worktree at the fetched default branch."""

    def lock_path(self) -> Path:
        directory = self.enterContext(tempfile.TemporaryDirectory())
        return Path(directory) / "patchcue.lock"

    def test_worker_runs_in_fresh_worktree_at_fetched_default_revision(self) -> None:
        fake = FakeBoundary()
        fake.default_revision = "d" * 40

        self.assertEqual(run_once(configuration(), fake, self.lock_path()), 0)

        [cwd] = fake.worker_cwds
        self.assertEqual(cwd, Path("../patchcue-runs/synthetic-repository"))
        self.assertIn(f"- Base revision: {'d' * 40}", fake.worklog)
        self.assertNotIn("- Base revision: pending", fake.worklog)
        self.assertEqual(
            fake.worktree_events, [("add", str(cwd)), ("remove", str(cwd))]
        )
        self.assertEqual(fake.live_worktrees, set())
        order = [
            call[:2] if call[0] == "git" else ("worker",)
            for call in fake.calls
            if call[0] in {"git", "worker"}
        ]
        self.assertEqual(
            order,
            [
                ("git", "ls-remote"),
                ("git", "fetch"),
                ("git", "rev-parse"),
                ("git", "worktree"),
                ("git", "worktree"),
                ("git", "rev-parse"),
                ("git", "worktree"),
                ("git", "rev-parse"),
                ("worker",),
                ("git", "worktree"),
            ],
        )
        add = next(call for call in fake.calls if call[:3] == ("git", "worktree", "add"))
        self.assertEqual(add[-1], "d" * 40)

    def test_each_resume_fetches_again_and_records_its_own_base(self) -> None:
        fake = TimeoutBoundary()
        lock = self.lock_path()
        self.assertEqual(run_once(configuration(), fake, lock), 0)
        self.assertIn(f"- Base revision: {'a' * 40}", fake.worklog)

        fake.default_revision = "e" * 40
        self.assertEqual(run_once(configuration(), fake, lock), 0)

        self.assertIn("- Attempt: 2", fake.worklog)
        self.assertIn(f"- Base revision: {'e' * 40}", fake.worklog)
        first, second = fake.worker_cwds
        self.assertEqual(first, second)  # one path per repository: one Codex trust entry
        self.assertEqual(len([call for call in fake.calls if call[:2] == ("git", "fetch")]), 2)
        self.assertEqual(fake.live_worktrees, set())

    def test_dirty_run_worktree_is_kept_then_set_aside_by_the_next_run(self) -> None:
        fake = TimeoutBoundary()
        fake.run_worktree_dirty = True
        lock = self.lock_path()

        stderr = StringIO()
        with redirect_stderr(stderr):
            self.assertEqual(run_once(configuration(), fake, lock), 0)
            [cwd] = fake.worker_cwds
            self.assertEqual(fake.live_worktrees, {str(cwd)})
            self.assertIn(f"kept run worktree {cwd}", stderr.getvalue())

            self.assertEqual(run_once(configuration(), fake, lock), 0)

        [kept] = [path for event, path in fake.worktree_events if event == "move"]
        self.assertRegex(kept, r"^\.\./patchcue-runs/synthetic-repository-kept-\d{8}T\d{12}Z$")
        self.assertIn(f"set aside previous run worktree as {kept}", stderr.getvalue())
        self.assertEqual(fake.worker_cwds, [cwd, cwd])
        self.assertIn("- State: delivered", fake.worklog)

    def test_fetch_failure_stops_before_any_worker(self) -> None:
        fake = FakeBoundary()
        fake.fetch_fails = True

        with self.assertRaisesRegex(RuntimeError, "default branch fetch failed"):
            run_once(configuration(), fake, self.lock_path())

        self.assertEqual(fake.worker_calls, [])
        self.assertEqual(fake.worktree_events, [])

    def test_orphaned_directory_is_preserved_and_issue_worker_completes(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        bare = root / "repository.git"
        bare.mkdir()
        orphan = root / "patchcue-runs/synthetic-repository"
        orphan.mkdir(parents=True)
        (orphan / "unfinished.txt").write_text("preserve this\n")
        fake = FakeBoundary()

        def runner(argv, cwd=None):
            if tuple(argv) == ("git", "rev-parse", "--absolute-git-dir") and cwd is None:
                return fake.completed(argv, stdout=str(bare) + "\n")
            return fake(argv, cwd=cwd)

        with redirect_stderr(StringIO()):
            self.assertEqual(run_once(configuration(), runner, self.lock_path(),
                                      reviewer_runner=fake.run_reviewer), 0)
        self.assertIn("- State: delivered", fake.worklog)
        [kept] = orphan.parent.glob("synthetic-repository-kept-*")
        self.assertEqual((kept / "unfinished.txt").read_text(), "preserve this\n")


def git(directory: Path, *arguments: str) -> str:
    return subprocess.run(
        ("git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *arguments),
        cwd=directory,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class RunWorktreeGitTests(unittest.TestCase):
    """The same git commands against a real bare clone of a local origin."""

    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.origin = self.root / "origin"
        self.origin.mkdir()
        git(self.origin, "init", "-q", "-b", "main")
        (self.origin / "AGENTS.md").write_text("old rules\n")
        git(self.origin, "add", "AGENTS.md")
        git(self.origin, "commit", "-q", "-m", "first")
        self.bare = self.root / "projects" / "synthetic.git"
        self.bare.parent.mkdir()
        git(self.root, "clone", "-q", "--bare", str(self.origin), str(self.bare))
        git(self.bare, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")
        # Origin moves on after the clone; nothing has fetched it yet.
        (self.origin / "AGENTS.md").write_text("current rules\n")
        git(self.origin, "commit", "-q", "-am", "second")
        self.current = git(self.origin, "rev-parse", "HEAD")

    def test_worktree_is_at_current_origin_and_removed_when_clean(self) -> None:
        runner = repository_runner(self.bare, 60)

        with run_worktree(configuration(), runner) as worktree:
            absolute = (self.bare / worktree.path).resolve()
            self.assertEqual(worktree.base_revision, self.current)
            self.assertEqual(
                absolute, self.root / "projects" / "patchcue-runs" / "synthetic-repository"
            )
            head = runner(("git", "rev-parse", "HEAD"), cwd=worktree.path)
            self.assertEqual(head.stdout.strip(), self.current)
            self.assertEqual((absolute / "AGENTS.md").read_text(), "current rules\n")

        self.assertFalse(absolute.exists())
        self.assertNotIn(str(absolute), git(self.bare, "worktree", "list"))

    def test_dirty_worktree_survives_for_the_next_attempt(self) -> None:
        runner = repository_runner(self.bare, 60)

        with (
            redirect_stderr(StringIO()),
            run_worktree(configuration(), runner) as worktree,
        ):
            absolute = (self.bare / worktree.path).resolve()
            (absolute / "uncommitted.txt").write_text("work in progress\n")
        self.assertTrue((absolute / "uncommitted.txt").is_file())

        with redirect_stderr(StringIO()), run_worktree(configuration(), runner):
            self.assertFalse((absolute / "uncommitted.txt").exists())
            [kept] = absolute.parent.glob("synthetic-repository-kept-*")
            self.assertEqual((kept / "uncommitted.txt").read_text(), "work in progress\n")

    def test_unregistered_directory_is_preserved_before_real_worktree_creation(self) -> None:
        orphan = self.bare.parent / "patchcue-runs/synthetic-repository"
        orphan.mkdir(parents=True)
        (orphan / "docker-artifact").mkdir()
        (orphan / "docker-artifact/data").write_bytes(b"unfinished work\x00")
        runner = repository_runner(self.bare, 60)
        with redirect_stderr(StringIO()), run_worktree(configuration(), runner):
            self.assertEqual((orphan / "AGENTS.md").read_text(), "current rules\n")
        [kept] = orphan.parent.glob("synthetic-repository-kept-*")
        self.assertEqual((kept / "docker-artifact/data").read_bytes(), b"unfinished work\x00")

    def test_unregistered_git_checkout_and_symlink_are_not_moved(self) -> None:
        orphan = self.bare.parent / "patchcue-runs/synthetic-repository"
        orphan.parent.mkdir()
        runner = repository_runner(self.bare, 60)
        orphan.symlink_to(self.origin, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, "unexpected run path"):
            with run_worktree(configuration(), runner):
                self.fail("worker must not start")
        self.assertTrue(orphan.is_symlink())
        orphan.unlink()
        git(self.root, "clone", "-q", str(self.origin), str(orphan))
        with self.assertRaisesRegex(RuntimeError, "unexpected run path"):
            with run_worktree(configuration(), runner):
                self.fail("worker must not start")
        self.assertTrue((orphan / ".git").is_dir())

    def test_doctor_accepts_the_bare_clone_and_rejects_a_checkout(self) -> None:
        def failures_for(path: Path) -> list[str]:
            runtime = self.root / "runtime"
            runtime.mkdir(exist_ok=True)
            config = OperatorConfiguration(
                (RegisteredRepository(path, configuration(), 1),), runtime, 60
            )

            def runner(argv, cwd=None):
                if argv[0] == "git":
                    return subprocess.run(argv, capture_output=True, text=True, check=False)
                if argv[:3] == ("gh", "repo", "view"):
                    return subprocess.CompletedProcess(argv, 0, '{"viewerPermission": "WRITE"}', "")
                if argv[:2] == ("gh", "api"):
                    page = [{"name": name} for name in controller_labels(READY_LABEL)]
                    return subprocess.CompletedProcess(argv, 0, json.dumps([page]), "")
                return subprocess.CompletedProcess(argv, 0, "", "")  # gh auth

            return [
                failure
                for failure in doctor(config, runner)
                if not failure.startswith("missing executable")
            ]

        self.assertEqual(failures_for(self.bare), [])
        problems = failures_for(self.origin)
        self.assertEqual(len(problems), 1)
        self.assertTrue(
            problems[0].startswith(f"registered path is not a bare clone: {self.origin}. ")
        )
        self.assertIn("patchcue init synthetic/repository", problems[0])
        subprocess.run(
            ("git", "-C", str(self.bare), "config", "remote.origin.fetch", "+refs/heads/main:refs/remotes/origin/main"),
            check=True,
        )
        (problem,) = failures_for(self.bare)
        self.assertTrue(
            problem.startswith(f"bare clone lacks the origin tracking refspec: {self.bare}. Run: patchcue init")
        )


if __name__ == "__main__":
    unittest.main()
