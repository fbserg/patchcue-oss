from __future__ import annotations

import unittest

from patchcue import (
    AWAITING_GO_LABEL,
    BLOCKED_LABEL,
    GO_LABEL,
    READY_LABEL,
    RUNNING_LABEL,
    Configuration,
    reconcile_state_labels,
)
from tests.fakes import FakeBoundary


class ReconcileLabelCallTests(unittest.TestCase):
    def configuration(self) -> Configuration:
        return Configuration(
            "synthetic/repository", frozenset({"trusted-user"}), READY_LABEL, ("worker",)
        )

    def edits(self, fake: FakeBoundary) -> list[tuple[str, ...]]:
        return [call for call in fake.calls if call[:3] == ("gh", "issue", "edit")]

    def test_known_labels_make_one_edit_removing_only_present_labels(self) -> None:
        fake = FakeBoundary()
        fake.labels = {RUNNING_LABEL, GO_LABEL}

        reconcile_state_labels(
            self.configuration(), 7, "awaiting-go", fake, frozenset(fake.labels)
        )

        [call] = self.edits(fake)
        self.assertEqual(
            list(call[call.index("--add-label"):]),
            ["--add-label", AWAITING_GO_LABEL, "--remove-label", GO_LABEL, "--remove-label", RUNNING_LABEL],
        )
        self.assertEqual(fake.labels, {AWAITING_GO_LABEL})

    def test_unknown_labels_still_make_one_edit(self) -> None:
        fake = FakeBoundary()
        fake.labels = {RUNNING_LABEL}

        reconcile_state_labels(self.configuration(), 7, "blocked", fake)

        self.assertEqual(len(self.edits(fake)), 1)
        self.assertEqual(fake.labels, {BLOCKED_LABEL})

    def test_matching_labels_make_no_edit(self) -> None:
        fake = FakeBoundary()
        fake.labels = {BLOCKED_LABEL}

        reconcile_state_labels(
            self.configuration(), 7, "blocked", fake, frozenset(fake.labels)
        )

        self.assertEqual(self.edits(fake), [])


if __name__ == "__main__":
    unittest.main()
