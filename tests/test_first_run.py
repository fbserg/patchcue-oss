"""First-run path: version, exit codes, defaults, init and doctor."""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import patchcue
from patchcue import (
    BLOCKED_LABEL,
    READY_LABEL,
    Configuration,
    OperatorConfiguration,
    RegisteredRepository,
)
from tests.fakes import FakeBoundary, run_all


class VersionTests(unittest.TestCase):
    def test_version_flag_prints_the_constant(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as stop:
            patchcue.main(["--version"])
        self.assertEqual(stop.exception.code, 0)
        self.assertEqual(out.getvalue().strip(), f"patchcue {patchcue.__version__}")
        self.assertEqual(patchcue.__version__, "0.1.0")


class ExitCodeTests(unittest.TestCase):
    def operator(self, root: Path) -> OperatorConfiguration:
        runtime, checkout = root / "runtime", root / "checkout"
        runtime.mkdir()
        checkout.mkdir()
        (checkout / ".git").mkdir()
        repository = RegisteredRepository(
            checkout,
            Configuration(
                "synthetic/repository",
                frozenset({"trusted-user"}),
                READY_LABEL,
                ("codex", "exec"),
            ),
            0,
        )
        return OperatorConfiguration((repository,), runtime, 60)

    def test_run_all_exits_zero_when_an_issue_ends_blocked(self) -> None:
        fake = FakeBoundary(worker_exit=3, outcome_comment=None)
        with tempfile.TemporaryDirectory() as temporary:
            code = run_all(self.operator(Path(temporary)), fake)
        self.assertIn(BLOCKED_LABEL, fake.labels)
        self.assertEqual(code, 0)


def gh_login(login: str = "octo"):
    """A runner that answers only the `gh api user` lookup."""
    calls: list[tuple[str, ...]] = []

    def runner(argv, cwd=None):
        calls.append(tuple(argv))
        assert tuple(argv) == ("gh", "api", "user"), argv
        return subprocess.CompletedProcess(argv, 0, f'{{"login": "{login}"}}', "")

    runner.calls = calls
    return runner


class DefaultsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        self.root = Path(self.home.name)
        env = {"HOME": self.home.name}
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("XDG_CONFIG_HOME", "XDG_STATE_HOME"):
            os.environ.pop(name, None)

    def write(self, text: str) -> Path:
        path = self.root / "patchcue.toml"
        path.write_text(text)
        return path

    def test_minimal_file_gets_every_default(self) -> None:
        runner = gh_login("octo")
        loaded = patchcue.configuration_from_toml(
            self.write('[[repositories]]\nrepository = "acme/widgets"\n'), runner
        )
        state = self.root / ".local/state/patchcue"
        self.assertEqual(loaded.runtime_directory, state / "runtime")
        self.assertEqual(loaded.timeout_seconds, 3600)
        (repo,) = loaded.repositories
        self.assertEqual(repo.path, state / "repos/acme-widgets.git")
        self.assertEqual(repo.polling_order, 1)
        self.assertEqual(repo.configuration.allowed_authors, frozenset({"octo"}))
        self.assertEqual(repo.configuration.trigger_label, READY_LABEL)
        self.assertEqual(
            repo.configuration.worker_command, patchcue.DEFAULT_WORKER_COMMANDS["codex"]
        )
        self.assertEqual(runner.calls, [("gh", "api", "user")])

    def test_login_is_looked_up_once_and_only_when_needed(self) -> None:
        runner = gh_login()
        patchcue.configuration_from_toml(
            self.write(
                '[[repositories]]\nrepository = "a/one"\n'
                '[[repositories]]\nrepository = "a/two"\n'
            ),
            runner,
        )
        self.assertEqual(len(runner.calls), 1)
        explicit = gh_login()
        patchcue.configuration_from_toml(
            self.write(
                '[[repositories]]\nrepository = "a/one"\nallowed_authors = ["me"]\n'
            ),
            explicit,
        )
        self.assertEqual(explicit.calls, [])

    def test_polling_order_follows_file_order(self) -> None:
        loaded = patchcue.configuration_from_toml(
            self.write(
                '[[repositories]]\nrepository = "a/one"\nallowed_authors = ["me"]\n'
                '[[repositories]]\nrepository = "a/two"\nallowed_authors = ["me"]\n'
            ),
            gh_login(),
        )
        self.assertEqual(
            [r.configuration.repository for r in loaded.repositories], ["a/one", "a/two"]
        )

    def test_xdg_directories_are_honoured(self) -> None:
        os.environ["XDG_CONFIG_HOME"] = str(self.root / "cfg")
        os.environ["XDG_STATE_HOME"] = str(self.root / "st")
        self.assertEqual(
            patchcue.default_config_path(), self.root / "cfg/patchcue/patchcue.toml"
        )
        loaded = patchcue.configuration_from_toml(
            self.write('[[repositories]]\nrepository = "a/b"\nallowed_authors = ["me"]\n')
        )
        self.assertEqual(loaded.runtime_directory, self.root / "st/patchcue/runtime")

    def test_signed_out_gh_names_the_fix_when_the_login_is_needed(self) -> None:
        def signed_out(argv, cwd=None):
            return subprocess.CompletedProcess(argv, 1, "", "gh auth login")

        with self.assertRaisesRegex(RuntimeError, "omits allowed_authors.*Run: gh auth login"):
            patchcue.configuration_from_toml(
                self.write('[[repositories]]\nrepository = "a/b"\n'), signed_out
            )

    def test_config_defaults_under_home(self) -> None:
        self.assertEqual(
            patchcue.default_config_path(), self.root / ".config/patchcue/patchcue.toml"
        )

    def test_cli_reads_the_default_config_when_none_is_passed(self) -> None:
        path = patchcue.default_config_path()
        path.parent.mkdir(parents=True)
        path.write_text('[[repositories]]\nrepository = "a/b"\nallowed_authors = ["me"]\n')
        with patch("patchcue.dry_run", return_value="ok") as dry:
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(patchcue.main(["dry-run"]), 0)
        self.assertEqual(dry.call_args.args[0].repositories[0].configuration.repository, "a/b")

    def test_supplied_values_override_and_stay_validated(self) -> None:
        loaded = patchcue.configuration_from_toml(
            self.write(
                '[operator]\nruntime_directory = "~/rt"\ntimeout_seconds = 5\n'
                'worker = "claude"\nworker_commands.codex = ["mycodex"]\n'
                '[[repositories]]\nrepository = "a/b"\npath = "~/clone.git"\n'
                'allowed_authors = ["me"]\npolling_order = 4\n'
            )
        )
        self.assertEqual(loaded.runtime_directory, self.root / "rt")
        self.assertEqual(loaded.timeout_seconds, 5)
        (repo,) = loaded.repositories
        self.assertEqual(repo.path, self.root / "clone.git")
        self.assertEqual(repo.polling_order, 4)
        self.assertEqual(repo.configuration.worker_command[0], "claude")
        for bad, message in (
            ("[operator]\ntimeout_seconds = 0\n", "timeout_seconds"),
            ('[operator]\nworker = "gemini"\n', "worker must name one of"),
            ("[operator]\nworker_commands.codex = []\n", "worker_commands.codex"),
        ):
            with self.subTest(bad=bad), self.assertRaisesRegex(RuntimeError, message):
                patchcue.configuration_from_toml(
                    self.write(
                        bad + '[[repositories]]\nrepository = "a/b"\nallowed_authors = ["me"]\n'
                    )
                )
        with self.assertRaisesRegex(RuntimeError, "invalid repository identity"):
            patchcue.configuration_from_toml(
                self.write('[[repositories]]\nrepository = "nonsense"\n'), gh_login()
            )

    def test_shipped_example_is_minimal_and_its_comments_are_the_defaults(self) -> None:
        text = Path("config/patchcue.example.toml").read_text()
        minimal = patchcue.configuration_from_toml(
            self.write(text), gh_login("your-gh-login")
        )
        uncommented = re.sub(r"^# (?=[\[a-z_.]+\s*(=|\]))", "", text, flags=re.M)
        # land_command and start_command have no default; drop them for the comparison.
        uncommented = re.sub(r"^(land_command|start_command).*\n", "", uncommented, flags=re.M)
        explicit = patchcue.configuration_from_toml(
            self.write(uncommented), gh_login("unused")
        )
        self.assertEqual(minimal, explicit)
        self.assertEqual(
            [line for line in text.splitlines() if line and not line.startswith("#")],
            ["[[repositories]]", 'repository = "OWNER/REPO"'],
        )


class InitBoundary:
    """Real git against a local bare remote. Every `gh` call is answered here."""

    def __init__(self, remote: Path, labels: set[str] | None = None) -> None:
        self.remote = remote
        self.labels = set() if labels is None else labels
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, argv, cwd=None):
        call = tuple(argv)
        self.calls.append(call)
        if call[:3] == ("gh", "repo", "clone"):
            destination = call[4]
            return subprocess.run(
                ("git", "clone", "--bare", "-q", str(self.remote), destination),
                capture_output=True, text=True, check=False,
            )
        if call[:2] == ("gh", "api") and "--paginate" in call:
            page = [{"name": name} for name in sorted(self.labels)]
            return subprocess.CompletedProcess(call, 0, json.dumps([page]), "")
        if call[:3] == ("gh", "label", "create"):
            self.labels.add(call[3])
            return subprocess.CompletedProcess(call, 0, "", "")
        if call == ("gh", "api", "user"):
            return subprocess.CompletedProcess(call, 0, '{"login": "octo"}', "")
        assert call[0] == "git", f"unexpected process: {call}"
        return subprocess.run(call, capture_output=True, text=True, check=False)


class InitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        patcher = patch.dict(os.environ, {"HOME": str(self.root / "home")})
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("XDG_CONFIG_HOME", "XDG_STATE_HOME"):
            os.environ.pop(name, None)
        work = self.root / "work"
        git = ("git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(work))
        subprocess.run(("git", "init", "-q", "-b", "main", str(work)), check=True)
        (work / "README").write_text("hi")
        subprocess.run((*git, "add", "."), check=True)
        subprocess.run((*git, "commit", "-qm", "init"), check=True)
        self.remote = self.root / "remote.git"
        subprocess.run(("git", "clone", "-q", "--bare", str(work), str(self.remote)), check=True)
        self.boundary = InitBoundary(self.remote)
        self.config = patchcue.default_config_path()

    def init(self, repository="acme/widgets", worker=None, authors=(), boundary=None):
        return patchcue.init_repository(
            self.config, repository, worker, list(authors), boundary or self.boundary
        )

    def test_creates_config_clone_labels_and_prints_the_next_steps(self) -> None:
        message = self.init()

        self.assertEqual(
            self.config.read_text(), '[[repositories]]\nrepository = "acme/widgets"\n'
        )
        clone = patchcue.default_repository_path("acme/widgets")
        git = lambda *a: subprocess.run(
            ("git", "-C", str(clone), *a), capture_output=True, text=True
        ).stdout.strip()
        self.assertEqual(git("rev-parse", "--is-bare-repository"), "true")
        self.assertEqual(git("config", "remote.origin.fetch"), patchcue.TRACKING_REFSPEC)
        self.assertIn("refs/remotes/origin/main", git("for-each-ref", "--format=%(refname)"))
        self.assertIn(patchcue.READY_LABEL, self.boundary.labels)
        self.assertEqual(len(self.boundary.labels), 8)
        self.assertTrue(patchcue.configuration_from_toml(self.config, self.boundary).runtime_directory.is_dir())
        self.assertIn("patchcue doctor", message)
        self.assertIn("patchcue run-all", message)
        self.assertIn(patchcue.READY_LABEL, message)
        self.assertNotIn("--config", message)

    def test_worker_and_authors_are_written_and_loadable(self) -> None:
        self.init(worker="claude", authors=("alice", "bob"))
        (repo,) = patchcue.configuration_from_toml(self.config).repositories
        self.assertEqual(repo.configuration.allowed_authors, frozenset({"alice", "bob"}))
        self.assertEqual(repo.configuration.worker_command[0], "claude")

    def test_second_repository_is_appended(self) -> None:
        self.init("acme/widgets", authors=("alice",))
        before = self.config.read_text()
        self.init("acme/gears", authors=("alice",))
        loaded = patchcue.configuration_from_toml(self.config)
        self.assertEqual(
            [r.configuration.repository for r in loaded.repositories],
            ["acme/widgets", "acme/gears"],
        )
        self.assertTrue(self.config.read_text().startswith(before))

    def test_rerun_on_a_registered_repository_repairs_clone_and_labels(self) -> None:
        self.init("acme/widgets", authors=("alice",))
        before = self.config.read_text()
        clone = patchcue.default_repository_path("acme/widgets")
        shutil.rmtree(clone)
        self.boundary.labels.discard(patchcue.RUNNING_LABEL)
        self.boundary.calls.clear()

        message = self.init("ACME/Widgets")

        self.assertEqual(self.config.read_text(), before)
        self.assertEqual(
            subprocess.run(
                ("git", "-C", str(clone), "rev-parse", "--is-bare-repository"),
                capture_output=True, text=True,
            ).stdout.strip(),
            "true",
        )
        self.assertIn(patchcue.RUNNING_LABEL, self.boundary.labels)
        self.assertIn("the file is unchanged", message)
        self.assertIn(f"Cloned ACME/Widgets to {clone}", message)
        self.assertIn(f"Created labels: {patchcue.RUNNING_LABEL}", message)
        self.assertIn("issue opened by alice", message)

        again = self.init("acme/widgets")
        self.assertEqual(self.config.read_text(), before)
        self.assertIn("Bare clone already exists", again)
        self.assertIn("All labels already exist", again)

    def test_failed_clone_leaves_no_config_and_rerun_succeeds(self) -> None:
        broken = InitBoundary(self.root / "missing.git")
        with self.assertRaisesRegex(RuntimeError, "clone of acme/widgets failed"):
            self.init(boundary=broken)
        self.assertFalse(self.config.exists())
        shutil.rmtree(patchcue.default_repository_path("acme/widgets"), ignore_errors=True)
        self.init()
        self.assertTrue(self.config.exists())

    def test_rerun_after_failed_labels_reuses_the_clone(self) -> None:
        class NoLabels(InitBoundary):
            def __call__(self, argv, cwd=None):
                if tuple(argv)[:3] == ("gh", "label", "create"):
                    return subprocess.CompletedProcess(argv, 1, "", "boom")
                return super().__call__(argv, cwd)

        with self.assertRaisesRegex(RuntimeError, "label bootstrap"):
            self.init(boundary=NoLabels(self.remote))
        self.assertFalse(self.config.exists())
        self.init()
        self.assertEqual(
            [c for c in self.boundary.calls if c[:3] == ("gh", "repo", "clone")], []
        )
        self.assertTrue(self.config.exists())

    def test_existing_non_bare_directory_is_refused(self) -> None:
        clone = patchcue.default_repository_path("acme/widgets")
        clone.mkdir(parents=True)
        with self.assertRaisesRegex(RuntimeError, "not a bare clone"):
            self.init()

    def test_invalid_repository_is_refused(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "OWNER/REPO"):
            self.init("nonsense")
        self.assertEqual(self.boundary.calls, [])

    def test_custom_config_path_appears_in_the_next_steps(self) -> None:
        self.config = self.root / "elsewhere.toml"
        self.assertIn(f"patchcue doctor --config {self.config}", self.init())

    def test_cli_wires_the_arguments_and_reports_errors_plainly(self) -> None:
        with patch("patchcue.init_repository", return_value="done") as init:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = patchcue.main(
                    ["init", "a/b", "--worker", "claude",
                     "--allowed-author", "x", "--allowed-author", "y"]
                )
        self.assertEqual((code, out.getvalue()), (0, "done\n"))
        init.assert_called_once_with(self.config, "a/b", "claude", ["x", "y"])
        err = io.StringIO()
        with (
            patch("patchcue.init_repository", side_effect=RuntimeError("nope")),
            contextlib.redirect_stderr(err),
        ):
            self.assertEqual(patchcue.main(["init", "a/b"]), 1)
        self.assertIn("patchcue init: nope", err.getvalue())
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            patchcue.main(["init", "a/b", "--worker", "gemini"])


class DoctorBoundary:
    """A healthy world by default. Each flag breaks one thing. No process starts."""

    def __init__(self, **broken) -> None:
        self.broken = broken
        self.calls: list[tuple[str, ...]] = []

    def done(self, argv, code=0, out=""):
        return subprocess.CompletedProcess(argv, code, out, "")

    def __call__(self, argv, cwd=None):
        call = tuple(argv)
        self.calls.append(call)
        b = self.broken
        if call == ("gh", "auth", "status"):
            return self.done(call, 1 if b.get("gh_auth") else 0)
        if call[:2] == ("codex", "login"):
            return self.done(call, 1 if b.get("codex_auth") else 0)
        if call[:2] == ("claude", "auth"):
            return self.done(call, 1 if b.get("claude_auth") else 0)
        if call[:3] == ("gh", "repo", "view"):
            if b.get("no_repo"):
                return self.done(call, 1)
            return self.done(call, 0, json.dumps({"viewerPermission": b.get("permission", "WRITE")}))
        if call[:2] == ("gh", "api"):
            names = [n for n in patchcue.controller_labels(READY_LABEL) if n not in b.get("labels_missing", ())]
            return self.done(call, 0, json.dumps([[{"name": n} for n in names]]))
        if call[-1] == "--is-bare-repository":
            return self.done(call, 0 if not b.get("not_bare") else 128, "true\n")
        if call[-3:] == ("config", "--get", "remote.origin.fetch"):
            return self.done(call, 0, "" if b.get("no_refspec") else patchcue.TRACKING_REFSPEC + "\n")
        if call[3:5] == ("ls-remote", "--exit-code"):
            return self.done(call, 2 if b.get("git_auth") else 0)
        raise AssertionError(f"unexpected process: {call}")


class DoctorTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "runtime").mkdir()
        self.installed = {"gh", "codex", "claude"}
        patcher = patch(
            "patchcue.shutil.which",
            side_effect=lambda name: f"/bin/{name}" if name in self.installed else None,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def config(self, worker: str = "codex", reviewer=patchcue.DEFAULT_REVIEWER_COMMAND):
        repo = RegisteredRepository(
            self.root / "clone.git",
            Configuration(
                "acme/widgets", frozenset({"me"}), READY_LABEL,
                patchcue.DEFAULT_WORKER_COMMANDS[worker], reviewer_command=tuple(reviewer),
            ),
            1,
        )
        return OperatorConfiguration((repo,), self.root / "runtime", 60)

    def check(self, config=None, **broken) -> list[str]:
        return patchcue.doctor(config or self.config(), DoctorBoundary(**broken))

    def test_healthy_setup_has_no_failures_and_runs_no_real_process(self) -> None:
        self.assertEqual(self.check(), [])

    def test_each_failure_is_one_line_that_says_what_to_run(self) -> None:
        cases = {
            "no_repo": "GitHub repository access failed: acme/widgets. Check the name, then run: gh repo view acme/widgets",
            "gh_auth": "GitHub authentication failed. Run: gh auth login",
            "codex_auth": "codex is not signed in. Run: codex login",
            "claude_auth": "claude is not signed in. Run: claude auth login",
            "permission": None,
            "not_bare": "registered path is not a bare clone:",
            "no_refspec": "bare clone lacks the origin tracking refspec:",
            "git_auth": "git cannot reach acme/widgets",
            "labels_missing": "missing labels on acme/widgets: patchcue:ready",
        }
        for key, expected in cases.items():
            value = {"permission": "READ", "labels_missing": (READY_LABEL,)}.get(key, True)
            with self.subTest(key):
                failures = self.check(**{key: value})
                self.assertEqual(len(failures), 1, failures)
                self.assertTrue("\n" not in failures[0])
                if expected:
                    self.assertTrue(failures[0].startswith(expected), failures[0])
        self.assertIn("lacks push access to acme/widgets (permission: READ)", self.check(permission="READ")[0])
        for key in ("not_bare", "no_refspec", "labels_missing"):
            value = (READY_LABEL,) if key == "labels_missing" else True
            self.assertTrue(
                self.check(**{key: value})[0].endswith("patchcue init acme/widgets"), key
            )
        flagged = patchcue.doctor(
            self.config(), DoctorBoundary(no_refspec=True), config_path=Path("/x/p.toml")
        )
        self.assertTrue(flagged[0].endswith("patchcue init acme/widgets --config /x/p.toml"))

    def test_a_signed_out_gh_skips_the_repository_checks(self) -> None:
        boundary = DoctorBoundary(gh_auth=True)
        patchcue.doctor(self.config(), boundary)
        self.assertEqual([c for c in boundary.calls if c[:2] in {("gh", "repo"), ("gh", "api")}], [])

    def test_missing_worker_and_default_reviewer_are_named_with_their_config_keys(self) -> None:
        self.installed = {"gh"}
        failures = self.check()
        self.assertEqual(len(failures), 2, failures)
        self.assertTrue(failures[0].startswith("missing executable: codex."))
        self.assertIn("`worker`", failures[0])
        self.assertTrue(failures[1].startswith("missing executable: claude."))
        self.assertIn("The default reviewer is `claude`, even when the worker is `codex`.", failures[1])
        self.assertIn("`reviewer_command`", failures[1])

    def test_a_custom_reviewer_gets_no_default_remark(self) -> None:
        self.installed = {"gh", "codex"}
        (failure,) = self.check(self.config(reviewer=("mine", "--x")))
        self.assertTrue(failure.startswith("missing executable: mine."))
        self.assertNotIn("default reviewer", failure)

    def test_shared_cli_is_checked_once(self) -> None:
        boundary = DoctorBoundary(claude_auth=True)
        failures = patchcue.doctor(self.config(worker="claude"), boundary)
        self.assertEqual(failures, ["claude is not signed in. Run: claude auth login"])
        self.assertEqual(len([c for c in boundary.calls if c[0] == "claude"]), 1)

    def test_missing_gh_is_reported_without_starting_it(self) -> None:
        self.installed = {"codex", "claude"}
        boundary = DoctorBoundary()
        failures = patchcue.doctor(self.config(), boundary)
        self.assertTrue(failures[0].startswith("missing executable: gh. Install the GitHub CLI"))
        self.assertEqual([c for c in boundary.calls if c[0] == "gh"], [])

    def test_missing_runtime_directory_says_how_to_create_it(self) -> None:
        (self.root / "runtime").rmdir()
        (failure,) = self.check()
        self.assertEqual(failure, f"unusable runtime directory: {self.root / 'runtime'}. Run: mkdir -p {self.root / 'runtime'}")

    def test_doctor_with_no_config_names_init(self) -> None:
        err = io.StringIO()
        with (
            patch.dict(os.environ, {"HOME": str(self.root)}),
            contextlib.redirect_stderr(err),
        ):
            os.environ.pop("XDG_CONFIG_HOME", None)
            self.assertEqual(patchcue.main(["doctor"]), 1)
        self.assertEqual(
            err.getvalue(),
            f"patchcue: no configuration at {self.root}/.config/patchcue/patchcue.toml. "
            "Run: patchcue init OWNER/REPO\n",
        )


if __name__ == "__main__":
    unittest.main()
