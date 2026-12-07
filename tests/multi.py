"""A fake GitHub holding many open issues, for counting `gh` calls per cycle."""
from __future__ import annotations

import json
import re

import patchcue
from tests.fakes import FakeBoundary

AUTHOR = "trusted-user"
STATES = [
    ("awaiting-go", patchcue.AWAITING_GO_LABEL),
    ("question", patchcue.QUESTION_LABEL),
    ("rejected", patchcue.REJECTED_LABEL),
    ("delivered", None),
    ("landed", patchcue.LANDED_LABEL),
    ("blocked", patchcue.BLOCKED_LABEL),
]


class MultiIssueBoundary(FakeBoundary):
    """Issues 100+ carry one state each."""

    def __init__(
        self, stateful: int = 0, with_ready_issue: bool = False, **kwargs
    ) -> None:
        super().__init__(**kwargs)
        self.with_ready_issue = with_ready_issue
        self.labels = {patchcue.READY_LABEL} if with_ready_issue else set()
        self.issues: dict[int, dict[str, object]] = {}
        for index in range(stateful):
            state, label = STATES[index % len(STATES)]
            number = 100 + index
            self.issues[number] = {"labels": {label} if label else set(), "comments": []}
            self.add_comment(
                number,
                patchcue.render_worklog(
                    number,
                    attempt=1,
                    state=state,
                    base_revision="a" * 40,
                    invocation_started_at="2026-01-01T00:00:00Z",
                    invocation_finished_at="2026-01-01T01:00:00Z",
                    process_outcome="ok",
                    artifact="none",
                    detail="synthetic",
                ),
            )

    def add_comment(self, number: int, body: str) -> None:
        self.issues[number]["comments"].append(
            {
                "id": self._next_comment_id,
                "body": body,
                "user": {"login": "controller-user"},
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
            }
        )
        self._next_comment_id += 1

    def graphql_threads(self):
        threads = {n: issue["comments"] for n, issue in self.issues.items()}
        if self.with_ready_issue:
            threads.update(super().graphql_threads())
        return threads

    def calls_matching(self, *prefix: str) -> list[tuple[str, ...]]:
        return [call for call in self.calls if call[: len(prefix)] == prefix]

    def __call__(self, argv, cwd=None):
        call = tuple(argv)
        if call[:4] == ("gh", "api", "--paginate", "--slurp") and "/issues?state=open" in call[-1]:
            self.calls.append(call)
            items = [
                {
                    "number": number,
                    "user": {"login": AUTHOR},
                    "created_at": f"2026-01-01T00:{number % 60:02d}:00Z",
                    "labels": [{"name": label} for label in sorted(issue["labels"])],
                    "body": "",
                }
                for number, issue in self.issues.items()
            ]
            if self.with_ready_issue:
                # The base fake's own issue, the one its worker and reviewer flow works.
                items.append(
                    {
                        "number": self.issue_number,
                        "user": {"login": self.author},
                        "created_at": "2026-01-02T00:00:00Z",
                        "labels": [{"name": label} for label in sorted(self.labels)],
                        "body": self.issue_body,
                    }
                )
            return self.completed(call, stdout=json.dumps([items]))
        match = (
            re.fullmatch(r"repos/[^/]+/[^/]+/issues/(\d+)/comments", call[-1])
            if call[:3] == ("gh", "api", "--paginate")
            else None
        )
        if match and int(match.group(1)) in self.issues:
            self.calls.append(call)
            return self.completed(call, stdout=json.dumps(self.issues[int(match.group(1))]["comments"]))
        post = (
            re.fullmatch(r"repos/[^/]+/[^/]+/issues/(\d+)/comments", call[4])
            if call[:4] == ("gh", "api", "--method", "POST")
            else None
        )
        if post and int(post.group(1)) in self.issues:
            self.calls.append(call)
            number = int(post.group(1))
            self.add_comment(number, call[-1].removeprefix("body="))
            return self.completed(call, stdout=json.dumps(self.issues[number]["comments"][-1]))
        if call[:3] == ("gh", "issue", "view") and "closedByPullRequestsReferences" in call[-1] and int(call[3]) in self.issues:
            self.calls.append(call)
            return self.completed(call, stdout=json.dumps({"closedByPullRequestsReferences": []}))
        if call[:3] == ("gh", "issue", "edit") and int(call[3]) in self.issues:
            self.calls.append(call)
            labels = self.issues[int(call[3])]["labels"]
            for index, flag in enumerate(call[:-1]):
                if flag == "--add-label":
                    labels.add(call[index + 1])
                if flag == "--remove-label":
                    labels.discard(call[index + 1])
            return self.completed(call)
        return super().__call__(argv, cwd)
