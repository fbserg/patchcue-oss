from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import patchcue
from patchcue import BLOCKED_LABEL, GO_LABEL, READY_LABEL, Configuration
from tests.fakes import run_once
from tests.multi import AUTHOR, MultiIssueBoundary

# Each case is a label set that sends the corrupted issue through a different cycle pass.
PASSES = {
    "ready": {READY_LABEL},
    "gate": {patchcue.AWAITING_GO_LABEL, GO_LABEL},
    "rejected override": {patchcue.REJECTED_LABEL, GO_LABEL},
    "durable reconcile": {patchcue.LANDED_LABEL},
    "running": {patchcue.RUNNING_LABEL},
}


class UnreadableWorklogTests(unittest.TestCase):
    def test_one_corrupted_worklog_blocks_only_its_issue(self) -> None:
        config = Configuration("synthetic/repository", frozenset({AUTHOR}), READY_LABEL, ("worker",))
        for name, labels in PASSES.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                fake = MultiIssueBoundary(stateful=1, with_ready_issue=True)
                fake.issues[100]["labels"] = set(labels)
                worklog = fake.issues[100]["comments"][0]
                worklog["body"] += "\n- State: blocked"  # repeated field
                corrupted = worklog["body"]
                lock = Path(directory) / "lock"

                run_once(config, fake, lock_path=lock, sleep=fake.sleep)

                self.assertIn("- State: delivered", fake.worklog)
                self.assertIn(BLOCKED_LABEL, fake.issues[100]["labels"])
                self.assertEqual(worklog["body"], corrupted)
                notes = fake.issues[100]["comments"][1:]
                self.assertEqual(len(notes), 1)
                self.assertIn("repeats the State field", notes[0]["body"])

                fake.calls.clear()
                run_once(config, fake, lock_path=lock, sleep=fake.sleep)

                self.assertEqual(len(fake.issues[100]["comments"]), 2)
                self.assertEqual(fake.mutations, [])


if __name__ == "__main__":
    unittest.main()
