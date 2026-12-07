from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import patchcue


GH_STUB = """#!/usr/bin/env bash
case "$1 $2" in
  "repo view") exit 1 ;;
  "repo create") git init --bare -q "$STUB_ORIGIN" ;;
  "repo clone") git clone -q "$STUB_ORIGIN" "$4" ;;
esac
exit 0
"""


class LiveSmokeConfigurationTests(unittest.TestCase):
    def test_provisioned_configuration_loads_with_real_loader(self) -> None:
        root = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as temporary:
            stubs = Path(temporary) / "bin"
            stubs.mkdir()
            for name, body in (("gh", GH_STUB), ("codex", "#!/usr/bin/env bash\n")):
                (stubs / name).write_text(body)
                (stubs / name).chmod(0o755)
            tmp = Path(temporary) / "tmp"
            tmp.mkdir()
            environment = os.environ | {
                "PATH": f"{stubs}:{os.environ['PATH']}",
                "TMPDIR": str(tmp),
                "STUB_ORIGIN": str(Path(temporary) / "origin.git"),
                "PATCHCUE_LIVE_SMOKE": "1",
                "PATCHCUE_SMOKE_REPOSITORY": "synthetic/repository",
                "PATCHCUE_SMOKE_TRUSTED_AUTHOR": "trusted-user",
                "GIT_AUTHOR_NAME": "t",
                "GIT_AUTHOR_EMAIL": "t@example.com",
                "GIT_COMMITTER_NAME": "t",
                "GIT_COMMITTER_EMAIL": "t@example.com",
            }
            result = subprocess.run(
                ["bash", "scripts/live-smoke", "provision"],
                cwd=root,
                env=environment,
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            config = tmp.glob("*/operator.toml")
            loaded = patchcue.configuration_from_toml(next(config))

        command = loaded.repositories[0].configuration.worker_command
        self.assertEqual(command[:2], ("codex", "exec"))
        self.assertIn("--approve-for-me", command)
        self.assertNotIn("--full-auto", command)


class LiveSmokeCleanupTests(unittest.TestCase):
    def test_recovery_docs_require_guarded_runtime_cleanup(self) -> None:
        documentation = (
            Path(__file__).parents[1] / "docs" / "operations.md"
        ).read_text()
        self.assertIn("cleanup-runtime --config", documentation)
        self.assertIn("Never manually delete runtime or lock files", documentation)
        self.assertNotIn(
            "delete files inside the private runtime directory", documentation
        )

    def test_cleanup_uses_no_bash4_only_mapfile(self) -> None:
        script = (Path(__file__).parents[1] / "scripts" / "live-smoke").read_text()
        self.assertNotIn("mapfile", script)

    def test_cleanup_refuses_manifest_that_names_an_unrelated_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            smoke = root / "smoke"
            smoke.mkdir()
            config = smoke / "operator.toml"
            config.write_text('repository = "synthetic/repository"\n')
            unrelated = root / "unrelated"
            unrelated.mkdir()
            marker = unrelated / "keep"
            marker.write_text("do not remove")
            (smoke / ".patchcue-smoke-owned").write_text(
                f"{config}\n{unrelated}\n{smoke / 'runtime'}\n"
            )
            environment = os.environ | {
                "PATCHCUE_LIVE_SMOKE": "1",
                "PATCHCUE_LIVE_SMOKE_DELETE": "1",
                "PATCHCUE_SMOKE_REPOSITORY": "synthetic/repository",
                "PATCHCUE_SMOKE_TRUSTED_AUTHOR": "trusted-user",
            }
            result = subprocess.run(
                ["bash", "scripts/live-smoke", "cleanup", str(config)],
                cwd=Path(__file__).parents[1],
                env=environment,
                check=False,
                capture_output=True,
                text=True,
            )
            marker_survived = marker.exists()

        self.assertEqual(result.returncode, 2)
        self.assertTrue(marker_survived)


if __name__ == "__main__":
    unittest.main()
