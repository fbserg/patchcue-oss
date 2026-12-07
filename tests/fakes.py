from __future__ import annotations

import json
import re
import subprocess
import tempfile
from collections.abc import Sequence
from pathlib import Path

import patchcue
from patchcue import (
    AWAITING_GO_LABEL,
    BLOCKED_LABEL,
    GO_LABEL,
    LANDED_LABEL,
    QUESTION_LABEL,
    READY_LABEL,
    REJECTED_LABEL,
    RUNNING_LABEL,
)

DEFAULT_PLAN_COMMENT = """<!-- patchcue:plan v=1 issue=7 -->
PROTOCOL: v1
GATE: none
ACCEPTANCE:
- synthetic acceptance
EVIDENCE:
- synthetic evidence"""
DEFAULT_OUTCOME_COMMENT = """<!-- patchcue:outcome v=1 issue=7 -->
OUTCOME: pr
PR: #9"""


def graphql_comment_batch(
    call: tuple[str, ...], open_threads: dict[int, list[dict[str, object]]]
) -> subprocess.CompletedProcess[str]:
    """Answer the controller's batched comment query, honouring the limits the query states."""
    variables = dict(
        arg.split("=", 1) for flag, arg in zip(call, call[1:]) if flag == "-f"
    )
    query = variables["query"]
    assert "$owner" in query and "databaseId" in query, query
    page_size = int(re.search(r"issues\([^)]*first: (\d+)", query)[1])
    comment_limit = int(re.search(r"comments\(first: (\d+)\)", query)[1])
    threads = sorted(open_threads.items())
    after = int(variables.get("cursor", 0))
    page = [(n, c) for n, c in threads if n > after][:page_size]
    more = bool(page) and page[-1][0] != threads[-1][0]
    nodes = [
        {
            "number": number,
            "comments": {
                "totalCount": len(comments),
                "nodes": [
                    {
                        "databaseId": c["id"],
                        "author": {"login": c["user"]["login"]},
                        "body": c["body"],
                        "createdAt": c.get("created_at", "2026-01-01T00:00:00Z"),
                        "updatedAt": c.get("updated_at", "2026-01-01T00:00:00Z"),
                    }
                    for c in comments[:comment_limit]
                ],
            },
        }
        for number, comments in page
    ]
    issues = {
        "pageInfo": {"hasNextPage": more, "endCursor": str(page[-1][0]) if page else None},
        "nodes": nodes,
    }
    return subprocess.CompletedProcess(
        call, 0, json.dumps({"data": {"repository": {"issues": issues}}})
    )


class FakeBoundary:
    """Stateful fake for GitHub, Git, worker, reviewer, and retry boundaries."""

    def __init__(
        self,
        *,
        author: str = "trusted-user",
        issue_body: str = "ordinary requirements",
        worker_exit: int = 0,
        draft_pr: bool = True,
        existing_draft_pr: bool = False,
        comment_author: str = "controller-user",
        worker_login: str = "controller-user",
        plan_comment: str | None = DEFAULT_PLAN_COMMENT,
        outcome_comment: str | None = DEFAULT_OUTCOME_COMMENT,
        pull_request_state: str = "OPEN",
        pull_request_is_draft: bool | None = None,
        pull_request_merged_at: str | None = None,
        pull_request_body: str = "",
        closing_reference_visible_after: int = 1,
        issue_number: int = 7,
        pull_request_number: int = 9,
        reviewer_output: str = (
            "VERDICT: proceed\n"
            "FINDINGS:\n"
            "- ACCEPTANCE: synthetic acceptance is asserted."
        ),
        reviewer_exit: int = 0,
        reviewer_timeout: bool = False,
        plan_reviewer_output: str = (
            "VERDICT: proceed\nFINDINGS:\n- None."
        ),
        plan_reviewer_exit: int = 0,
        plan_reviewer_timeout: bool = False,
        issue_title: str = "synthetic issue title",
    ) -> None:
        self.issue_title = issue_title
        # Each land call pops one entry; an Exception entry is raised (a controller crash).
        self.land_results: list[subprocess.CompletedProcess[str] | BaseException] = []
        self.land_calls: list[tuple[tuple[str, ...], Path, int]] = []
        self.land_timeout = False
        self.issue_number = issue_number
        self.pull_request_number = pull_request_number
        self.author = author
        self.issue_body = issue_body
        self.worker_exit = worker_exit
        self.draft_pr = draft_pr
        self.draft_pr_visible = existing_draft_pr
        self.comment_author = comment_author
        self.worker_login = worker_login
        self.plan_comment = (
            plan_comment.replace("issue=7", f"issue={issue_number}")
            if plan_comment is not None
            else None
        )
        self.outcome_comment = (
            outcome_comment.replace("issue=7", f"issue={issue_number}").replace(
                "PR: #9", f"PR: #{pull_request_number}"
            )
            if outcome_comment is not None
            else None
        )
        self.pull_request_state = pull_request_state
        self.pull_request_is_draft = (
            pull_request_state == "OPEN"
            if pull_request_is_draft is None
            else pull_request_is_draft
        )
        self.pull_request_merged_at = pull_request_merged_at
        self.head_sha = "c" * 40
        self.pull_request_diff = "diff --git a/file b/file\n+synthetic change\n"
        self.reviewer_output = reviewer_output
        self.reviewer_exit = reviewer_exit
        self.reviewer_timeout = reviewer_timeout
        self.plan_reviewer_output = plan_reviewer_output
        self.plan_reviewer_exit = plan_reviewer_exit
        self.plan_reviewer_timeout = plan_reviewer_timeout
        self.closing_reference_visible_after = closing_reference_visible_after
        self.closing_reference_lookups = 0
        self.issue_closed = False
        self.labels = {READY_LABEL}
        self.created_labels: set[str] = set()
        self.available_labels = {
            READY_LABEL,
            RUNNING_LABEL,
            BLOCKED_LABEL,
            QUESTION_LABEL,
            AWAITING_GO_LABEL,
            GO_LABEL,
            REJECTED_LABEL,
            LANDED_LABEL,
        }
        self.comments: dict[tuple[str, int], list[dict[str, object]]] = {
            ("issue", issue_number): [],
            ("pr", pull_request_number): [],
        }
        self.calls: list[tuple[str, ...]] = []
        self.worker_calls: list[tuple[str, ...]] = []
        self.reviewer_calls: list[tuple[str, ...]] = []
        self.default_revision = "a" * 40
        self.fetch_fails = False
        self.run_worktree_dirty = False
        self.live_worktrees: set[str] = set()
        self.worktree_metadata: dict[str, tempfile.TemporaryDirectory] = {}
        self.worktree_events: list[tuple[str, str]] = []
        self.worker_cwds: list[Path | None] = []
        self.reviewer_inputs: list[str] = []
        self.plan_reviewer_calls: list[tuple[str, ...]] = []
        self.plan_reviewer_inputs: list[str] = []
        self.reviewer_cwds: list[Path] = []
        self.reviewer_timeouts: list[int] = []
        self.reviewer_cwd_existed_during_call: list[bool] = []
        self.sleep_calls: list[float] = []
        self.timeline_events: list[dict[str, object]] = []
        self.created_branches: list[str] = []
        self.created_pull_requests: list[str] = []
        self.pull_requests: dict[int, dict[str, object]] = {
            pull_request_number: {
                "number": pull_request_number,
                "state": pull_request_state,
                "isDraft": self.pull_request_is_draft,
                "url": f"urn:patchcue:pull:{pull_request_number}",
                "headRefOid": self.head_sha,
                "body": pull_request_body,
                "mergedAt": pull_request_merged_at,
            }
        }
        self._next_comment_id = 101
        if existing_draft_pr:
            if self.plan_comment is not None:
                self.add_issue_comment(self.plan_comment)
            if self.outcome_comment is not None:
                self.add_issue_comment(self.outcome_comment)

    @property
    def comment(self) -> dict[str, object] | None:
        for comment in self.comments[("issue", self.issue_number)]:
            if "patchcue:run" in str(comment.get("body", "")):
                return comment
        return None

    @comment.setter
    def comment(self, value: dict[str, object] | None) -> None:
        comments = [
            comment
            for comment in self.comments[("issue", self.issue_number)]
            if "patchcue:run" not in str(comment.get("body", ""))
        ]
        if value is not None:
            comments.insert(0, value)
        self.comments[("issue", self.issue_number)] = comments

    def merge_after_outcome(self, checkpoint: str) -> None:
        """Checkpoint hook: the pull request merges after PatchCue verified it as a draft."""
        if checkpoint == "before-terminal-publication":
            self.pull_requests[self.pull_request_number].update(
                state="MERGED", mergedAt="2026-09-20T12:00:00Z"
            )

    def add_issue_comment(
        self, body: str, *, author: str | None = None, issue_number: int | None = None
    ) -> dict[str, object]:
        return self._add_comment(
            "issue",
            issue_number or self.issue_number,
            body,
            author or self.worker_login,
        )

    def add_pr_comment(
        self, body: str, *, author: str | None = None, pr_number: int | None = None
    ) -> dict[str, object]:
        return self._add_comment(
            "pr",
            pr_number or self.pull_request_number,
            body,
            author or self.worker_login,
        )

    def _add_comment(
        self, kind: str, number: int, body: str, author: str
    ) -> dict[str, object]:
        comment = {
            "id": self._next_comment_id,
            "body": body,
            "user": {"login": author},
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        }
        self._next_comment_id += 1
        self.comments.setdefault((kind, number), []).append(comment)
        return comment

    def sleep(self, seconds: float) -> None:
        self.sleep_calls.append(seconds)

    def apply_label(self, label: str, *, actor: str, applied_at: str) -> None:
        self.labels.add(label)
        self.timeline_events.append(
            {
                "event": "labeled",
                "label": {"name": label},
                "actor": {"login": actor},
                "created_at": applied_at,
            }
        )

    def __call__(
        self, argv: Sequence[str], cwd: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        call = tuple(argv)
        self.calls.append(call)
        if call[:2] == ("git", "ls-remote"):
            return self.completed(
                call,
                stdout=f"ref: refs/heads/main\tHEAD\n{self.default_revision}\tHEAD\n",
            )
        if call[:2] == ("git", "fetch"):
            if self.fetch_fails:
                return self.completed(call, returncode=128, stderr="synthetic fetch failure")
            return self.completed(call)
        if call == ("git", "rev-parse", "--verify", "refs/remotes/origin/main^{commit}"):
            return self.completed(call, stdout=self.default_revision + "\n")
        if call == ("git", "worktree", "prune"):
            return self.completed(call)
        if call == ("git", "rev-parse", "--absolute-git-dir"):
            if cwd is not None:
                assert str(cwd) in self.live_worktrees
                metadata = tempfile.TemporaryDirectory()
                self.worktree_metadata[str(cwd)] = metadata
                return self.completed(call, stdout=f"{metadata.name}\n")
            return self.completed(call, stdout="/synthetic/repository.git\n")
        if call == ("git", "worktree", "list", "--porcelain"):
            lines = ["worktree /synthetic/repository.git", "bare", ""]
            for path in sorted(self.live_worktrees):
                lines += [f"worktree /synthetic/{path.removeprefix('../')}", "detached", ""]
            return self.completed(call, stdout="\n".join(lines))
        if call[:3] == ("git", "worktree", "move"):
            assert call[3] in self.live_worktrees, call
            self.live_worktrees.discard(call[3])
            self.live_worktrees.add(call[4])
            self.worktree_events.append(("move", call[4]))
            return self.completed(call)
        if call[:4] == ("git", "worktree", "add", "--detach"):
            assert call[4] not in self.live_worktrees, call
            self.live_worktrees.add(call[4])
            self.worktree_events.append(("add", call[4]))
            return self.completed(call)
        if call[:3] == ("git", "worktree", "remove"):
            self.worktree_events.append(("remove", call[3]))
            metadata = self.worktree_metadata.pop(call[3], None)
            if metadata is not None:
                metadata.cleanup()
            if self.run_worktree_dirty:
                return self.completed(
                    call, returncode=128, stderr="fatal: contains modified or untracked files"
                )
            self.live_worktrees.discard(call[3])
            return self.completed(call)
        if call == ("gh", "api", "user"):
            return self.completed(call, stdout=json.dumps({"login": "controller-user"}))
        if call[:3] == ("gh", "api", "graphql"):
            return self._graphql(call)
        if call[:3] == ("gh", "label", "create"):
            self.created_labels.add(call[3])
            self.available_labels.add(call[3])
            return self.completed(call)
        if call[:4] == ("gh", "api", "--paginate", "--slurp"):
            endpoint = call[-1]
            if endpoint.endswith(f"/issues/{self.issue_number}/timeline?per_page=100"):
                return self.completed(call, stdout=json.dumps([self.timeline_events]))
            if endpoint.endswith("/labels?per_page=100"):
                labels = [{"name": label} for label in sorted(self.available_labels)]
                return self.completed(call, stdout=json.dumps([labels]))
            recent = "/issues?state=all&since=" in endpoint
            if recent or endpoint.endswith("/issues?state=open&per_page=100"):
                issue = {
                    "number": self.issue_number,
                    "user": {"login": self.author},
                    "created_at": "2026-01-01T00:00:00Z",
                    "labels": [{"name": label} for label in sorted(self.labels)],
                    "body": self.issue_body,
                }
                return self.completed(call, stdout=json.dumps([[issue] if recent or not self.issue_closed else []]))
        if call[:3] == ("gh", "issue", "list"):
            issues = []
            requested_label = (
                call[call.index("--label") + 1] if "--label" in call else None
            )
            if requested_label is None or requested_label in self.labels:
                issues.append(
                    {
                        "number": self.issue_number,
                        "author": {"login": self.author},
                        "createdAt": "2026-01-01T00:00:00Z",
                        "labels": [{"name": label} for label in sorted(self.labels)],
                        "body": self.issue_body,
                    }
                )
            return self.completed(call, stdout=json.dumps(issues))
        if call[:3] == ("gh", "api", "--paginate"):
            if call[-1].endswith(f"/issues/{self.issue_number}/timeline"):
                return self.completed(call, stdout=json.dumps(self.timeline_events))
            match = re.fullmatch(
                r"repos/[^/]+/[^/]+/(issues|pulls)/(\d+)/comments", call[-1]
            )
            if match is None:
                return self.completed(
                    call, returncode=2, stderr="unknown comments endpoint"
                )
            number = int(match.group(2))
            kind = (
                "pr"
                if match.group(1) == "pulls" or number in self.pull_requests
                else "issue"
            )
            comments = self.comments.get((kind, number), [])
            return self.completed(call, stdout=json.dumps(comments))
        if call[:4] == ("gh", "api", "--method", "POST"):
            endpoint = call[4]
            match = re.fullmatch(
                r"repos/[^/]+/[^/]+/(issues|pulls)/(\d+)/comments", endpoint
            )
            if match is None:
                return self.completed(call, returncode=2, stderr="unknown comment POST")
            number = int(match.group(2))
            kind = (
                "pr"
                if match.group(1) == "pulls" or number in self.pull_requests
                else "issue"
            )
            comment = self._add_comment(
                kind,
                number,
                call[-1].removeprefix("body="),
                self.comment_author,
            )
            return self.completed(call, stdout=json.dumps(comment))
        if call[:4] == ("gh", "api", "--method", "PATCH"):
            comment_id = int(call[4].rsplit("/", 1)[-1])
            for comments in self.comments.values():
                for comment in comments:
                    if comment["id"] == comment_id:
                        comment["body"] = call[-1].removeprefix("body=")
                        return self.completed(call, stdout=json.dumps(comment))
            return self.completed(call, returncode=2, stderr="unknown comment PATCH")
        if call[:3] == ("gh", "issue", "reopen"):
            self.issue_closed = False
            return self.completed(call)
        if call[:3] == ("gh", "issue", "close"):
            self.issue_closed = True
            return self.completed(call)
        if call[:3] == ("gh", "issue", "edit"):
            for index, flag in enumerate(call[:-1]):
                if flag == "--add-label":
                    self.labels.add(call[index + 1])
                if flag == "--remove-label":
                    removed = call[index + 1]
                    self.labels.discard(removed)
                    if removed == GO_LABEL:
                        self.timeline_events.append(
                            {
                                "event": "unlabeled",
                                "label": {"name": removed},
                                "actor": {"login": "controller-user"},
                                "created_at": "2026-09-02T20:00:00Z",
                            }
                        )
            return self.completed(call)
        if call[:3] == ("gh", "issue", "view") and "title,body" in call:
            return self.completed(
                call,
                stdout=json.dumps({"title": self.issue_title, "body": self.issue_body}),
            )
        if call[:3] == ("gh", "issue", "view") and "comments" in call[-1].split(","):
            number = int(call[3])
            return self.completed(call, stdout=json.dumps({
                "number": number,
                "title": self.issue_title,
                "body": self.issue_body,
                "comments": self.comments.get(("issue", number), []),
                "labels": [{"name": label} for label in sorted(self.labels)],
            }))
        if call == ("git", "rev-parse", "--show-toplevel"):
            assert cwd is not None and str(cwd) in self.live_worktrees, cwd
            return self.completed(call, stdout=f"/synthetic/{str(cwd).removeprefix('../')}\n")
        if call[:3] == ("gh", "issue", "view"):
            self.closing_reference_lookups += 1
            reference_visible = (
                self.draft_pr
                and self.draft_pr_visible
                and self.closing_reference_lookups
                >= self.closing_reference_visible_after
            )
            references = (
                [
                    {
                        "id": f"urn:patchcue:pull-node:{self.pull_request_number}",
                        "number": self.pull_request_number,
                        "url": f"https://github.com/{call[call.index('--repo') + 1]}/pull/{self.pull_request_number}",
                    }
                ]
                if reference_visible
                else []
            )
            return self.completed(
                call,
                stdout=json.dumps({"closedByPullRequestsReferences": references}),
            )
        if call[:3] == ("gh", "pr", "view"):
            number = int(call[3])
            pull_request = self.pull_requests.get(number)
            if pull_request is None:
                return self.completed(call, returncode=1, stderr="unknown pull request")
            return self.completed(call, stdout=json.dumps(pull_request))
        if call[:3] == ("gh", "pr", "diff"):
            return self.completed(call, stdout=self.pull_request_diff)
        if call[:2] == ("claude", "-p"):
            self.reviewer_calls.append(call)
            return self.completed(call)
        if call[:2] == ("codex", "exec") or call[:1] == ("worker",):
            self.record_worker_cwd(cwd)
            return self._invoke_worker(call)
        return self.completed(call, returncode=2, stderr="unknown synthetic argv")

    def run_reviewer(
        self,
        argv: Sequence[str],
        review_input: str,
        cwd: Path,
        timeout_seconds: int,
    ) -> subprocess.CompletedProcess[str]:
        call = tuple(argv)
        if call[:1] == ("land-cmd",):
            self.calls.append(call)
            assert str(cwd).removeprefix("/synthetic/") in {
                w.removeprefix("../") for w in self.live_worktrees
            }, cwd
            self.land_calls.append((call, cwd, timeout_seconds))
            if self.land_timeout:
                raise subprocess.TimeoutExpired(call, timeout_seconds)
            result = self.land_results.pop(0)
            if isinstance(result, BaseException):
                raise result
            if result.returncode == 0:
                self.pull_requests[self.pull_request_number].update(
                    state="MERGED", mergedAt="2026-01-02T00:00:00Z"
                )
            return result
        self.calls.append(call)
        self.reviewer_cwds.append(cwd)
        self.reviewer_timeouts.append(timeout_seconds)
        self.reviewer_cwd_existed_during_call.append(cwd.is_dir())
        is_plan_review = "PULL REQUEST DIFF" not in review_input
        if is_plan_review:
            self.plan_reviewer_calls.append(call)
            self.plan_reviewer_inputs.append(review_input)
            if self.plan_reviewer_timeout:
                raise subprocess.TimeoutExpired(call, timeout_seconds)
            return self.completed(
                call,
                returncode=self.plan_reviewer_exit,
                stdout=self.plan_reviewer_output,
                stderr="synthetic plan reviewer failure" if self.plan_reviewer_exit else "",
            )
        self.reviewer_calls.append(call)
        self.reviewer_inputs.append(review_input)
        if self.reviewer_timeout:
            raise subprocess.TimeoutExpired(call, timeout_seconds)
        return self.completed(
            call,
            returncode=self.reviewer_exit,
            stdout=self.reviewer_output,
            stderr="synthetic reviewer failure" if self.reviewer_exit else "",
        )

    def graphql_threads(self) -> dict[int, list[dict[str, object]]]:
        """Open issue number to its comments, for the batched comment query."""
        if self.issue_closed:
            return {}
        return {self.issue_number: self.comments.get(("issue", self.issue_number), [])}

    def _graphql(self, call: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        return graphql_comment_batch(call, self.graphql_threads())

    def record_worker_cwd(self, cwd: Path | None) -> None:
        """A worker runs only inside a run worktree that exists for that call."""
        assert cwd is not None and str(cwd) in self.live_worktrees, cwd
        self.worker_cwds.append(cwd)

    def _invoke_worker(self, call: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        self.worker_calls.append(call)
        if self.worker_exit == 0 and self.draft_pr:
            self.created_branches.append(f"patchcue/{self.issue_number}")
            self.created_pull_requests.append(
                f"urn:patchcue:pull:{self.pull_request_number}"
            )
            self.draft_pr_visible = True
        if self.plan_comment is not None:
            self.add_issue_comment(self.plan_comment)
        if self.outcome_comment is not None:
            self.add_issue_comment(self.outcome_comment)
            if (
                self.pull_request_state == "CLOSED"
                and "OUTCOME: superseded" in self.outcome_comment
            ):
                self.add_pr_comment(self.outcome_comment)
        return self.completed(call, returncode=self.worker_exit)

    @staticmethod
    def completed(
        argv: tuple[str, ...],
        *,
        returncode: int = 0,
        stdout: str = "",
        stderr: str = "",
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, returncode, stdout, stderr)

    @property
    def worklog(self) -> str:
        comment = self.comment
        assert comment is not None
        return str(comment["body"])

    @property
    def mutations(self) -> list[tuple[str, ...]]:
        return [
            call
            for call in self.calls
            if call[:4]
            in {
                ("gh", "api", "--method", "POST"),
                ("gh", "api", "--method", "PATCH"),
            }
            or call[:3] in {("gh", "issue", "edit"), ("gh", "label", "create")}
        ]

    def assert_blocked(self) -> None:
        assert BLOCKED_LABEL in self.labels
        assert RUNNING_LABEL not in self.labels
        assert "- State: blocked" in self.worklog


# The controller takes its reviewer runner as an argument. These entry points
# hand the fake boundary's own reviewer to it, so a test never starts a real CLI.
def reviewer_of(runner):
    """The runner's own fake reviewer, or one that fails a test that did not expect a review."""
    if hasattr(runner, "run_reviewer"):
        return runner.run_reviewer

    def unexpected_review(argv, review_input, cwd, timeout_seconds):
        raise RuntimeError("this test runner has no reviewer runner")

    return unexpected_review


def run_once(config, runner, *args, **kwargs):
    if "reviewer_runner" not in kwargs:
        kwargs["reviewer_runner"] = reviewer_of(runner)
    return patchcue.run_once(config, runner, *args, **kwargs)


def run_all(config, runner, **kwargs):
    if "reviewer_runner" not in kwargs:
        kwargs["reviewer_runner"] = reviewer_of(runner)
    return patchcue.run_all(config, runner, **kwargs)


def operator_resume_question(operator, repository, issue_number, runner, **kwargs):
    if "reviewer_runner" not in kwargs:
        kwargs["reviewer_runner"] = reviewer_of(runner)
    return patchcue.operator_resume_question(operator, repository, issue_number, runner, **kwargs)


def operator_override_rejection(operator, repository, issue_number, expected_head, runner, **kwargs):
    if "reviewer_runner" not in kwargs:
        kwargs["reviewer_runner"] = reviewer_of(runner)
    return patchcue.operator_override_rejection(
        operator, repository, issue_number, expected_head, runner, **kwargs
    )
