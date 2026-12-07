"""Turn trusted GitHub issues into local Codex or Claude Code runs that end in a draft pull request."""

from __future__ import annotations

import argparse
import fcntl
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import MISSING, dataclass, fields, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

import tomllib

__version__ = "0.1.0"

READY_LABEL = "patchcue:ready"
RUNNING_LABEL = "patchcue:running"
BLOCKED_LABEL = "patchcue:blocked"
QUESTION_LABEL = "patchcue:question"
AWAITING_GO_LABEL = "patchcue:awaiting-go"
GO_LABEL = "patchcue:go"
REJECTED_LABEL = "patchcue:rejected"
LANDED_LABEL = "patchcue:landed"
DEFAULT_REVIEWER_COMMAND = ("claude", "-p", "--model", "sonnet")
DEFAULT_REVIEW_TIMEOUT_SECONDS = 600
# Relative to the registered bare clone: /srv/x.git runs in /srv/patchcue-runs/.
DEFAULT_TIMEOUT_SECONDS = 3600
DEFAULT_WORKER = "codex"
DEFAULT_WORKER_COMMANDS = {
    "codex": (
        "codex", "exec", "--approve-for-me",
        "-c", "sandbox_workspace_write.network_access=true",
    ),
    "claude": (
        "claude", "-p", "--model", "opus", "--effort", "high",
        "--dangerously-skip-permissions",
    ),
}
TRACKING_REFSPEC = "+refs/heads/*:refs/remotes/origin/*"
RUN_WORKTREE_PARENT = Path("..") / "patchcue-runs"
STATE_LABELS = {
    "blocked": BLOCKED_LABEL,
    "question": QUESTION_LABEL,
    "awaiting-go": AWAITING_GO_LABEL,
    "rejected": REJECTED_LABEL,
    "landed": LANDED_LABEL,
}
MANAGED_LABELS = frozenset({RUNNING_LABEL, *STATE_LABELS.values()})
PULL_REQUEST_FREE_LABELS = frozenset({AWAITING_GO_LABEL, QUESTION_LABEL})
PARKED_STATES = frozenset(
    {
        "question",
        "awaiting-go",
        "rejected",
    }
)
TERMINAL_STATES = frozenset(
    {"blocked", "superseded", "delivered", "landed"}
)
# The land command exits 0 when it landed the fix.
LAND_OUTPUT_TAIL_LINES = 20
DEFAULT_LAND_TIMEOUT_SECONDS = 5400
DURABLE_STATES = PARKED_STATES | TERMINAL_STATES
REPOSITORY_PATTERN = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
ReviewerRunner = Callable[
    [Sequence[str], str, Path, int], subprocess.CompletedProcess[str]
]
Checkpoint = Callable[[str], None]


def no_checkpoint(label: str) -> None:
    """The default checkpoint. Tests inject one that raises to simulate a crash."""


Sleeper = Callable[[float], None]
_held_lock_descriptors: list[int] = []


class Runner(Protocol):
    """Runs one argv. Without cwd it runs in the registered bare clone."""

    def __call__(
        self, argv: Sequence[str], cwd: Path | None = None
    ) -> subprocess.CompletedProcess[str]: ...


class CommandTimeoutError(RuntimeError):
    def __init__(self, timeout_seconds: int) -> None:
        self.timeout_seconds = timeout_seconds
        super().__init__(
            f"command exceeded configured timeout of {timeout_seconds} seconds"
        )


@dataclass(frozen=True)
class Configuration:
    repository: str
    allowed_authors: frozenset[str]
    trigger_label: str
    worker_command: tuple[str, ...]
    gate_surfaces: tuple[str, ...] = ()
    reviewer_command: tuple[str, ...] = DEFAULT_REVIEWER_COMMAND
    review_timeout_seconds: int = DEFAULT_REVIEW_TIMEOUT_SECONDS
    auto_approve_gates: bool = False
    # A repository-provided argv that merges and releases a reviewed PR. The
    # controller never merges itself. None keeps the draft PR as the delivery boundary.
    land_command: tuple[str, ...] | None = None
    land_timeout_seconds: int = DEFAULT_LAND_TIMEOUT_SECONDS
    # Idempotent start notice, before the worker starts. Appends repository and issue.
    start_command: tuple[str, ...] | None = None


@dataclass(frozen=True)
class RegisteredRepository:
    """One explicitly registered bare clone; this is not discovery state."""

    path: Path
    configuration: Configuration
    polling_order: int


@dataclass(frozen=True)
class OperatorConfiguration:
    repositories: tuple[RegisteredRepository, ...]
    runtime_directory: Path
    timeout_seconds: int
    parked_age_days: int = 3


@dataclass(frozen=True)
class RunWorktree:
    """One worker run's detached checkout; path is relative to the bare clone."""

    path: Path
    base_revision: str


@dataclass(frozen=True)
class RunResult:
    exit_code: int
    invoked_worker: bool


@dataclass(frozen=True)
class Issue:
    number: int
    author: str
    created_at: str
    labels: frozenset[str]
    body: str = ""


@dataclass(frozen=True)
class Worklog:
    comment_id: int | None
    attempt: int
    state: str
    base_revision: str
    invocation_started_at: str
    invocation_finished_at: str
    process_outcome: str
    artifact: str
    detail: str
    body: str
    review_proceed: int = 0
    review_reject: int = 0
    question_resume_after: int = 0
    authorization: str = "none"
    rejection: str = "none"
    context: str = "none"


@dataclass(frozen=True)
class ParsedWorkerState:
    state: str
    detail: str
    artifact: str = "none"
    rejection: str = "none"


@dataclass(frozen=True)
class GateApproval:
    actor: str
    applied_at: str


@dataclass(frozen=True)
class ParkedIssueStatus:
    issue_number: int
    state: str
    age_seconds: float
    problem: str | None = None


@dataclass(frozen=True)
class StatusReport:
    text: str
    stale_parked_count: int


def run_command(
    argv: Sequence[str], cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        check=False,
        capture_output=True,
        text=True,
        cwd=cwd,
        pass_fds=tuple(_held_lock_descriptors),
    )


def require_success(result: subprocess.CompletedProcess[str], operation: str) -> str:
    if result.returncode != 0:
        detail = result.stderr.strip() or "no diagnostic output"
        raise RuntimeError(f"{operation} failed: {detail}")
    return result.stdout


def read_json(result: subprocess.CompletedProcess[str], operation: str) -> object:
    output = require_success(result, operation)
    try:
        return json.loads(output)
    except json.JSONDecodeError as error:
        raise RuntimeError(f"{operation} returned invalid JSON") from error


def paginated_items(
    result: subprocess.CompletedProcess[str], operation: str
) -> list[object]:
    return [item for page in read_json(result, operation) for item in page]


def discover_issues(
    config: Configuration,
    label: str,
    runner: Runner,
    *,
    issues: Sequence[Issue] | None = None,
) -> list[Issue]:
    snapshot = discover_open_issues(config, runner) if issues is None else issues
    return [
        issue
        for issue in snapshot
        if issue.author in config.allowed_authors
        and label in issue.labels
        and BLOCKED_LABEL not in issue.labels
    ]


def discover_labeled_issues(
    config: Configuration,
    label: str,
    runner: Runner,
    *,
    issues: Sequence[Issue] | None = None,
) -> list[Issue]:
    """Read a label exactly as GitHub exposes it, including terminal issues."""
    snapshot = discover_open_issues(config, runner) if issues is None else issues
    return [issue for issue in snapshot if label in issue.labels]


def discover_open_issues(config: Configuration, runner: Runner) -> list[Issue]:
    return discover_issue_snapshot(config, runner, "state=open&per_page=100")


def discover_issue_snapshot(
    config: Configuration, runner: Runner, query: str
) -> list[Issue]:
    payload = paginated_items(
        runner(
            (
                "gh",
                "api",
                "--paginate",
                "--slurp",
                "-H",
                "Accept: application/vnd.github+json",
                f"repos/{config.repository}/issues?{query}",
            )
        ),
        "issue discovery",
    )
    return sorted(
        [
            Issue(
                int(item["number"]),
                comment_login(item),
                str(item["created_at"]),
                frozenset(label["name"] for label in item["labels"]),
                str(item.get("body", "")),
            )
            for item in payload
            if "pull_request" not in item
        ],
        key=lambda issue: (issue.created_at, issue.number),
    )


def discover_issue(
    config: Configuration,
    label: str,
    runner: Runner,
    *,
    issues: Sequence[Issue] | None = None,
    require: str | None = None,
    exclude: str | None = None,
) -> Issue | None:
    """The oldest trusted unblocked issue with `label`, optionally also with `require` and without `exclude`."""
    for issue in discover_issues(config, label, runner, issues=issues):
        if (require is None or require in issue.labels) and (
            exclude is None or exclude not in issue.labels
        ):
            return issue
    return None


def marker(issue_number: int) -> str:
    return f"<!-- patchcue:run v=2 issue={issue_number} -->"


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# Rendered order of the worklog lines. Authority records sit directly under State.
# find_worklog takes the first match for each label, so no later free text can
# shadow them. Adding a worklog field is one Worklog attribute and one row here.
WORKLOG_LINES = (
    ("Attempt", "attempt"),
    ("State", "state"),
    ("Authorization", "authorization"),
    ("Rejection", "rejection"),
    ("Context", "context"),
    ("Base revision", "base_revision"),
    ("Invocation started", "invocation_started_at"),
    ("Invocation finished", "invocation_finished_at"),
    ("Last process outcome", "process_outcome"),
    ("Verified artifact", "artifact"),
    ("Review proceed", "review_proceed"),
    ("Review reject", "review_reject"),
    ("Result", "detail"),
    ("Question resume after comment", "question_resume_after"),
)
WORKLOG_AUTHORITY = ("authorization", "rejection", "context")
WORKLOG_STORED_ELSEWHERE = frozenset({"comment_id", "body"})


GRANT = r"{} by \S+ at \S+"
TIMEOUT = r"Worker command exceeded configured timeout of \d+ seconds\."
# The exact records the controller writes. Anything else in a stored field is a forgery.
AUTHORITY_FORMATS = {
    "authorization": (
        r"Gate approved by \S+ at \S+ for plan comment \d+"
        + "|"
        + GRANT.format(
            r"(?:Question resume authorized|Plan review rejection overridden)"
        )
    ),
    "rejection": (
        r"Review rejected pull request #\d+ at [0-9a-fA-F]{40}\."
        r"|Plan review rejected the plan for issue #\d+ in comment \d+\."
    ),
    "context": (
        rf"(?:Retry after blocked: .+|{TIMEOUT})(?:; {TIMEOUT})*"
    ),
}


def render_worklog(issue_number: int, **values: object) -> str:
    worklog = Worklog(None, body="", **values)
    lines = [marker(issue_number), "## PatchCue run", ""]
    for label, attribute in WORKLOG_LINES:
        value = getattr(worklog, attribute)
        if attribute == "question_resume_after" and not value:
            continue
        # A value that spans lines could carry a fake `- State: x` field line.
        text = " ".join(str(value).splitlines())
        lines.append(f"- {label}: {text}")
    return "\n".join(lines)


class WorklogError(RuntimeError):
    """A worklog comment that cannot be trusted: repeated, malformed or forged."""


def find_worklog(
    config: Configuration,
    issue_number: int,
    runner: Runner,
    *,
    comments: Sequence[dict[str, object]] | None = None,
) -> Worklog | None:
    controller = controller_login(runner)
    payload = issue_comments(config, issue_number, runner) if comments is None else comments
    first_line = marker(issue_number)
    matches = [
        comment
        for comment in payload
        if (str(comment.get("body", "")).splitlines() or [""])[0] == first_line
        and comment_login(comment) == controller
    ]
    if len(matches) > 1:
        raise WorklogError(f"issue #{issue_number} has multiple PatchCue worklogs")
    if not matches:
        return None
    body = str(matches[0]["body"])

    invalid = WorklogError(f"issue #{issue_number} has an invalid PatchCue worklog")
    by_name = {f.name: f for f in fields(Worklog)}
    values: dict[str, object] = {}
    labels = {label for label, _ in WORKLOG_LINES}
    found: dict[str, tuple[int, str]] = {}
    for index, line in enumerate(body.split("\n")):
        match = re.fullmatch(r"- ([^:]+): (.+)", line)
        if match is None or match.group(1) not in labels:
            continue
        if match.group(1) in found:
            raise WorklogError(f"issue #{issue_number} worklog repeats the {match.group(1)} field")
        found[match.group(1)] = (index, match.group(2))
    result_index = found["Result"][0] if "Result" in found else None
    for label, attribute in WORKLOG_LINES:
        spec = by_name[attribute]
        # Authority records are read only from their own lines above the result.
        if label not in found or (
            attribute in WORKLOG_AUTHORITY and found[label][0] > result_index
        ):
            if spec.default is MISSING:
                raise invalid
            values[attribute] = spec.default
            continue
        text = found[label][1]
        if spec.type == "int":
            if re.fullmatch(r"\d+", text) is None:
                raise invalid
            values[attribute] = int(text)
        else:
            values[attribute] = text
    for attribute, pattern in AUTHORITY_FORMATS.items():
        if values[attribute] != "none" and re.fullmatch(pattern, values[attribute]) is None:
            raise WorklogError(f"issue #{issue_number} has an invalid {attribute} record")
    return Worklog(int(matches[0]["id"]), body=body, **values)


def comment_login(comment: dict[str, object]) -> object:
    """The author login of a GitHub comment; GitHub sends `"user": null` for deleted accounts."""
    user = comment.get("user")
    return user.get("login") if isinstance(user, dict) else None


def controller_login(runner: Runner) -> str:
    payload = read_json(runner(("gh", "api", "user")), "controller identity lookup")
    return payload["login"]


def cycle_runner(runner: Runner) -> Runner:
    """Cache only the immutable authenticated login during one controller cycle."""
    identity: subprocess.CompletedProcess[str] | None = None

    def run(
        argv: Sequence[str], cwd: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        nonlocal identity
        if tuple(argv) != ("gh", "api", "user"):
            return runner(argv, cwd=cwd)
        if identity is None:
            identity = runner(argv)
        return identity

    return run


def issue_comments(
    config: Configuration, issue_number: int, runner: Runner
) -> list[dict[str, object]]:
    endpoint = f"repos/{config.repository}/issues/{issue_number}/comments"
    command = ("gh", "api", "--paginate", endpoint)
    result = runner(command)
    if result.returncode != 0 and re.search(
        r"\(HTTP (?:404|502|503|504)\)", result.stderr
    ):
        # Retry only this GET, before interpreting state or invoking any mutation.
        time.sleep(1)
        result = runner(command)
    return read_json(result, f"issue comment lookup GET {endpoint}")


# One query answers the durable-state pass for the whole repository. Cost is far below
# GitHub's 500,000 node limit: 1 + 50 issues + 50 * 100 comments per page.
COMMENT_BATCH_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    issues(states: OPEN, first: 50, after: $cursor, orderBy: {field: CREATED_AT, direction: ASC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number
        comments(first: 100) {
          totalCount
          nodes { databaseId author { login } body createdAt updatedAt }
        }
      }
    }
  }
}
"""


def open_issue_comments(
    config: Configuration, runner: Runner
) -> dict[int, list[dict[str, object]]]:
    """Comments of every open issue, shaped like the REST comments `find_worklog` reads.

    An issue with more comments than the query returned is left out, so the caller
    reads that one the usual way and never misses a worklog."""
    owner, name = config.repository.split("/")
    found: dict[int, list[dict[str, object]]] = {}
    cursor = None
    while True:
        argv = ["gh", "api", "graphql", "-f", f"query={COMMENT_BATCH_QUERY}", "-f", f"owner={owner}", "-f", f"name={name}"]
        if cursor is not None:
            argv += ["-f", f"cursor={cursor}"]
        page = read_json(runner(tuple(argv)), "issue comment batch")["data"]["repository"]["issues"]
        for node in page["nodes"]:
            comments = node["comments"]
            if comments["totalCount"] > len(comments["nodes"]):
                continue
            found[node["number"]] = [
                {
                    "id": comment["databaseId"],
                    "body": comment["body"],
                    "user": None if comment["author"] is None else {"login": comment["author"]["login"]},
                    "created_at": comment["createdAt"],
                    "updated_at": comment["updatedAt"],
                }
                for comment in comments["nodes"]
            ]
        if not page["pageInfo"]["hasNextPage"]:
            return found
        cursor = page["pageInfo"]["endCursor"]


def latest_go_label_event(
    config: Configuration, issue_number: int, runner: Runner
) -> GateApproval | None:
    payload = read_json(
        runner(
            (
                "gh",
                "api",
                "--paginate",
                "-H",
                "Accept: application/vnd.github+json",
                f"repos/{config.repository}/issues/{issue_number}/timeline",
            )
        ),
        "issue timeline lookup",
    )
    latest: GateApproval | None = None
    for event in payload:
        if event.get("event") not in {"labeled", "unlabeled"}:
            continue
        if event["label"]["name"] != GO_LABEL:
            continue
        if event["event"] == "unlabeled":
            latest = None
            continue
        latest = GateApproval(event["actor"]["login"], event["created_at"])
    return latest


def marked_worker_comment_records(
    config: Configuration,
    issue_number: int,
    runner: Runner,
    *,
    comments: Sequence[dict[str, object]] | None = None,
) -> tuple[dict[str, object] | None, dict[str, object] | None]:
    """Return the last trusted plan and outcome comment records in GitHub order."""
    trusted_login = controller_login(runner)
    plan_marker = f"<!-- patchcue:plan v=1 issue={issue_number} -->"
    outcome_marker = f"<!-- patchcue:outcome v=1 issue={issue_number} -->"
    plan: dict[str, object] | None = None
    outcome: dict[str, object] | None = None
    if comments is None:
        comments = issue_comments(config, issue_number, runner)
    for comment in comments:
        if comment_login(comment) != trusted_login:
            continue
        body = str(comment.get("body", ""))
        first_line = body.splitlines()[0] if body.splitlines() else ""
        if first_line == plan_marker:
            plan = comment
            outcome = None
        if first_line == outcome_marker:
            outcome = comment
    return plan, outcome


def marked_worker_comments(
    config: Configuration,
    issue_number: int,
    runner: Runner,
    comments: Sequence[dict[str, object]] | None = None,
) -> tuple[str | None, str | None]:
    """Return the last trusted plan and outcome comment bodies in GitHub order."""
    plan, outcome = marked_worker_comment_records(
        config, issue_number, runner, comments=comments
    )
    return (
        None if plan is None else str(plan["body"]),
        None if outcome is None else str(outcome["body"]),
    )


def marked_plan_comment_record(
    config: Configuration, issue_number: int, runner: Runner
) -> dict[str, object] | None:
    """Return the last trusted marked plan comment record, with its comment id."""
    plan, _ = marked_worker_comment_records(config, issue_number, runner)
    return plan


def protocol_value(body: str, key: str) -> str | None:
    match = re.search(rf"^{re.escape(key)}:[^\S\n]*(.*?)[^\S\n]*$", body, re.MULTILINE)
    return None if match is None else match.group(1)


def protocol_choice(body: str, key: str) -> str | None:
    """A fixed-enum protocol value, tolerating the plan's evidence suffix.

    Workers may add a reason after the value (`GATE: required - drops a column`).
    The choice is the text before the first spaced dash; the reason is kept
    on the issue but never parsed.
    """
    value = protocol_value(body, key)
    if value is None:
        return None
    return re.split(r"\s+[—–-]\s", value, maxsplit=1)[0].strip()


def question_state(body: str, source: str) -> ParsedWorkerState:
    if re.search(r"^QUESTION:[ \t]*\S", body, re.MULTILINE) is None:
        return ParsedWorkerState("blocked", "Question outcome requires QUESTION.")
    return ParsedWorkerState(
        "question", f"Worker {source} asks a question."
    )


def evidence_file_candidates(plan: str) -> frozenset[str]:
    evidence = re.search(
        r"^EVIDENCE:\s*$\n(?P<body>.*?)(?=^[A-Z][A-Z_]*:|\Z)",
        plan,
        re.MULTILINE | re.DOTALL,
    )
    if evidence is None:
        return frozenset()
    candidates: set[str] = set()
    for line in evidence.group("body").splitlines():
        path_pattern = (
            r"(?:\.?\.?/)?[A-Za-z0-9_.@+-]+(?:/[A-Za-z0-9_.@+-]+)+"
            r"|[A-Za-z0-9_.@+-]+\.[A-Za-z0-9_.@+-]+"
        )
        for token in re.findall(path_pattern, line):
            candidates.add(token.removeprefix("./"))
    return frozenset(candidates)


def plan_requires_gate(config: Configuration, plan: str, gate: str) -> bool:
    if gate == "required":
        return True
    return any(
        fnmatch.fnmatchcase(path, pattern)
        for path in evidence_file_candidates(plan)
        for pattern in config.gate_surfaces
    )


def parse_worker_state(
    config: Configuration,
    issue_number: int,
    worker_exit_code: int,
    runner: Runner,
    sleep: Sleeper,
    worklog: Worklog,
    records: tuple[dict[str, object] | None, dict[str, object] | None],
    timeout_detail: str | None = None,
) -> ParsedWorkerState:
    plan_record, outcome_record = records
    resumed_plan = plan_record is not None and int(plan_record["id"]) <= worklog.question_resume_after
    if outcome_record is not None and int(outcome_record["id"]) <= worklog.question_resume_after:
        outcome_record = None
    if outcome_record is None and timeout_detail is not None:
        return ParsedWorkerState("incomplete", timeout_detail)
    if resumed_plan and outcome_record is None:
        return ParsedWorkerState("blocked", "Question resume produced no new plan or outcome.")
    outcome = str(outcome_record["body"]) if outcome_record is not None else None
    if plan_record is None:
        return ParsedWorkerState("blocked", "Worker posted no trusted protocol plan.")
    plan = str(plan_record["body"])
    if protocol_value(plan, "PROTOCOL") != "v1":
        return ParsedWorkerState("blocked", "Worker plan has an unknown PROTOCOL.")
    gate = protocol_choice(plan, "GATE")
    if gate not in {"required", "none"}:
        return ParsedWorkerState("blocked", "Worker plan has an invalid GATE.")
    if not resumed_plan and re.search(r"^QUESTION:[ \t]*\S", plan, re.MULTILINE):
        return question_state(plan, "plan")
    if outcome is None:
        if worker_exit_code != 0:
            return ParsedWorkerState(
                "blocked",
                f"Worker exited with status {worker_exit_code} and posted no outcome.",
            )
        if plan_requires_gate(config, plan, gate):
            return ParsedWorkerState(
                "awaiting-go",
                "Worker plan requires an authorized go decision.",
            )
        return ParsedWorkerState(
            "incomplete",
            "Worker exited successfully without a protocol outcome.",
        )
    outcome_value = protocol_value(outcome, "OUTCOME")
    if outcome_value == "question":
        return question_state(outcome, "outcome")
    if outcome_value == "superseded":
        return ParsedWorkerState(
            "superseded",
            "Worker reported superseded work.",
        )
    if outcome_value != "pr":
        return ParsedWorkerState(
            "blocked", "Worker posted an unknown OUTCOME."
        )
    pull_request_number = protocol_value(outcome, "PR")
    pull_request_match = (
        None
        if pull_request_number is None
        else re.fullmatch(r"#?(\d+)", pull_request_number)
    )
    if pull_request_match is None:
        return ParsedWorkerState(
            "blocked",
            "Worker PR outcome has no valid pull request number.",
        )
    draft_pr = linked_open_draft_pr(
        config,
        issue_number,
        runner,
        sleep=sleep,
        expected_pull_request_number=int(pull_request_match.group(1)),
    )
    if draft_pr is None:
        return ParsedWorkerState(
            "blocked",
            "Worker PR outcome has no linked open draft pull request.",
        )
    detail = f"Verified open draft PR: {draft_pr['url']}"
    return ParsedWorkerState(
        "awaiting-review",
        detail,
        str(draft_pr["url"]),
    )


def persist_worklog(
    config: Configuration,
    issue_number: int,
    worklog: Worklog,
    runner: Runner,
) -> Worklog:
    body = render_worklog(
        issue_number,
        **{
            f.name: getattr(worklog, f.name)
            for f in fields(Worklog)
            if f.name not in WORKLOG_STORED_ELSEWHERE
        },
    )
    if worklog.comment_id is None:
        endpoint = f"repos/{config.repository}/issues/{issue_number}/comments"
        method = "POST"
    else:
        endpoint = f"repos/{config.repository}/issues/comments/{worklog.comment_id}"
        method = "PATCH"
    payload = read_json(
        runner(("gh", "api", "--method", method, endpoint, "-f", f"body={body}")),
        "worklog update",
    )
    return replace(worklog, comment_id=int(payload["id"]), body="")


def edit_labels(
    config: Configuration,
    issue_number: int,
    runner: Runner,
    *,
    add: Sequence[str] = (),
    remove: Sequence[str] = (),
) -> None:
    argv = ["gh", "issue", "edit", str(issue_number), "--repo", config.repository]
    for label in add:
        argv.extend(("--add-label", label))
    for label in remove:
        argv.extend(("--remove-label", label))
    require_success(runner(tuple(argv)), "label update")


def controller_labels(trigger_label: str) -> dict[str, tuple[str, str]]:
    """Every label the controller uses, with its colour and description."""
    return {
        trigger_label: ("1f883d", "Eligible for PatchCue"),
        RUNNING_LABEL: ("fbca04", "PatchCue worker is active"),
        BLOCKED_LABEL: ("d73a4a", "PatchCue needs recovery"),
        QUESTION_LABEL: ("d876e3", "PatchCue needs an answer"),
        AWAITING_GO_LABEL: ("f9d0c4", "PatchCue awaits authorized approval"),
        GO_LABEL: ("2da44e", "Authorized human approval for PatchCue"),
        REJECTED_LABEL: ("b60205", "PatchCue review rejected the change"),
        LANDED_LABEL: ("2da44e", "PatchCue landed the fix"),
    }


def repository_label_names(repository: str, runner: Runner) -> set[str]:
    discovered = paginated_items(
        runner(
            (
                "gh",
                "api",
                "--paginate",
                "--slurp",
                "-H",
                "Accept: application/vnd.github+json",
                f"repos/{repository}/labels?per_page=100",
            )
        ),
        "label discovery",
    )
    return {item["name"] for item in discovered}


def bootstrap_labels(config: Configuration, runner: Runner) -> list[str]:
    """Create missing controller labels before issue mutations. Return the created names."""
    available = repository_label_names(config.repository, runner)
    created: list[str] = []
    for label, (color, description) in controller_labels(config.trigger_label).items():
        if label in available:
            continue
        require_success(
            runner(
                (
                    "gh",
                    "label",
                    "create",
                    label,
                    "--repo",
                    config.repository,
                    "--color",
                    color,
                    "--description",
                    description,
                )
            ),
            f"label bootstrap for {label}",
        )
        created.append(label)
    return created


def worker_prompt(
    config: Configuration,
    issue_number: int,
    *,
    resume: bool = False,
    rework: str | None = None,
) -> str:
    contract = (
        Path(__file__).with_name("prompts").joinpath("resolve-issue.md").read_text()
    )
    prompt = contract.replace("{{REPOSITORY}}", config.repository).replace(
        "{{ISSUE_NUMBER}}", str(issue_number)
    )
    if resume:
        prompt += "\nThis is a recovery invocation. Resume from the saved plan, branch and issue comments for this repository and issue; do not start the work over.\n"
    if rework is not None:
        prompt += "\n" + rework + "\n"
    return prompt


def diff_rework_instruction(pull_request_number: int, head_sha: str) -> str:
    return (
        f"PatchCue's diff review rejected pull request #{pull_request_number} at head {head_sha}. "
        "Read the review comment on that pull request whose first line is "
        f"`<!-- patchcue:review v=1 sha={head_sha} -->`. Address every cited RULE "
        "finding, push the fix to the same branch, and post a new marked outcome. "
        "This is the single rework PatchCue grants; a second rejection parks the issue."
    )


def plan_rework_instruction(issue_number: int, plan_comment_id: int) -> str:
    return (
        f"PatchCue's plan review rejected the marked plan in issue #{issue_number} comment "
        f"{plan_comment_id}. Read the review comment on the issue whose first line is "
        f"`<!-- patchcue:plan-review v=1 id={plan_comment_id} -->`. Address every cited RULE "
        "finding and post a revised marked plan. Then stop at the gate exactly as the "
        "original plan did: no branch, no outcome. This is the single rework PatchCue grants; "
        "a second rejection parks the issue."
    )


def fetch_default_revision(runner: Runner) -> str:
    """Fetch origin into the bare clone and return the remote default branch head."""
    advertised = require_success(
        runner(("git", "ls-remote", "--symref", "origin", "HEAD")),
        "default branch lookup",
    )
    match = re.search(r"^ref: refs/heads/(\S+)\tHEAD$", advertised, re.MULTILINE)
    if match is None:
        raise RuntimeError(
            f"default branch lookup named no HEAD branch: {advertised.strip()}"
        )
    require_success(
        runner(("git", "fetch", "--prune", "--no-tags", "origin")),
        "default branch fetch",
    )
    return require_success(
        runner(
            (
                "git",
                "rev-parse",
                "--verify",
                f"refs/remotes/origin/{match.group(1)}^{{commit}}",
            )
        ),
        "default branch revision",
    ).strip()


@contextmanager
def run_worktree(config: Configuration, runner: Runner) -> Iterator[RunWorktree]:
    """Give one worker run a fresh detached worktree at the remote default branch.

    The path is the same for every run of a repository: Codex records each new
    working directory as a trusted project in its config.toml, and one run at a time
    needs only one path. After the run PatchCue removes the worktree. Git refuses
    to remove one with uncommitted or untracked files; the next run moves it aside
    to `<path>-kept-<UTC time>` untouched, as it does after a controller crash.
    """
    revision = fetch_default_revision(runner)
    path = RUN_WORKTREE_PARENT / config.repository.replace("/", "-")
    require_success(runner(("git", "worktree", "prune")), "run worktree prune")
    listing = require_success(
        runner(("git", "worktree", "list", "--porcelain")), "run worktree list"
    )
    git_directory = Path(require_success(
        runner(("git", "rev-parse", "--absolute-git-dir")), "run repository path"
    ).strip())
    absolute = (git_directory / path).resolve()
    kept = f"{path}-kept-{datetime.now(UTC).strftime('%Y%m%dT%H%M%S%fZ')}"
    if any(
        line.startswith("worktree ")
        and line.endswith(f"/{RUN_WORKTREE_PARENT.name}/{path.name}")
        for line in listing.splitlines()
    ):
        require_success(
            runner(("git", "worktree", "move", str(path), kept)),
            "setting aside the previous run worktree",
        )
        print(f"set aside previous run worktree as {kept}", file=sys.stderr)
    elif os.path.lexists(git_directory / path):
        previous = git_directory / path
        if previous.is_symlink() or not previous.is_dir() or os.path.lexists(previous / ".git"):
            raise RuntimeError(f"refusing to move unexpected run path {previous}")
        # Git cannot move a directory left after its worktree metadata was removed.
        # Preserve every byte, including root-owned Docker artifacts, then retry.
        previous.rename(git_directory / kept)
        print(f"set aside orphaned run directory {absolute} as {kept}", file=sys.stderr)
    require_success(
        runner(("git", "worktree", "add", "--detach", str(path), revision)),
        "run worktree creation",
    )
    try:
        yield RunWorktree(path, revision)
    finally:
        removal = runner(("git", "worktree", "remove", str(path)))
        if removal.returncode != 0:
            print(
                f"kept run worktree {path}: "
                f"{removal.stderr.strip() or 'git refused removal'}",
                file=sys.stderr,
            )


def resume_worker_argv(
    config: Configuration,
    issue_number: int,
    worklog: Worklog,
    rework: str | None = None,
) -> tuple[str, ...]:
    """A fresh worker invocation; `codex exec resume` requires an opaque session id."""
    return (
        *config.worker_command,
        worker_prompt(
            config,
            issue_number,
            resume=True,
            rework=rework,
        ),
    )


def default_lock_path(config: Configuration) -> Path:
    return (
        Path(tempfile.gettempdir())
        / f"patchcue-{config.repository.replace('/', '-')}.lock"
    )


@contextmanager
def process_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(descriptor)
        yield False
        return
    try:
        os.set_inheritable(descriptor, True)
        _held_lock_descriptors.append(descriptor)
        yield True
    finally:
        _held_lock_descriptors.remove(descriptor)
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def lock_is_active(path: Path) -> bool:
    """Inspect a lock without creating a runtime directory or lock file."""
    if not path.exists():
        return False
    descriptor = os.open(path, os.O_RDWR)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        return False
    finally:
        os.close(descriptor)


def linked_open_draft_pr(
    config: Configuration,
    issue_number: int,
    runner: Runner,
    *,
    sleep: Sleeper = time.sleep,
    retries: int = 3,
    expected_pull_request_number: int | None = None,
    accept_merged: bool = False,
) -> dict[str, object] | None:
    """Find a linked draft PR. The review stage opts in to a PR that merged after verification.

    The closing reference is limited to the registered repository.
    """
    if retries < 0:
        raise ValueError("closing reference retries must not be negative")
    for attempt in range(retries + 1):
        payload = read_json(
            runner(
                (
                    "gh",
                    "issue",
                    "view",
                    str(issue_number),
                    "--repo",
                    config.repository,
                    "--json",
                    "closedByPullRequestsReferences",
                )
            ),
            "draft pull request reconciliation",
        )
        for reference in payload["closedByPullRequestsReferences"]:
            pull_request_number = reference["number"]
            if (
                expected_pull_request_number is not None
                and pull_request_number != expected_pull_request_number
            ):
                continue
            reference_url = str(reference.get("url", ""))
            expected_url = f"https://github.com/{config.repository}/pull/{pull_request_number}"
            if reference_url.casefold() != expected_url.casefold():
                continue
            pull_request = read_json(
                runner(
                    (
                        "gh",
                        "pr",
                        "view",
                        str(pull_request_number),
                        "--repo",
                        config.repository,
                        "--json",
                        "number,state,isDraft,url,headRefOid,body,mergedAt",
                    )
                ),
                "draft pull request hydration",
            )
            if (
                pull_request.get("state") == "OPEN"
                and pull_request.get("isDraft") is True
            ):
                return pull_request
            if accept_merged and pull_request.get("state") == "MERGED":
                return pull_request
        if attempt < retries:
            sleep(15.0 * (attempt + 1))
    return None


def pull_request_number_from_outcome(
    config: Configuration,
    issue_number: int,
    runner: Runner,
    comments: Sequence[dict[str, object]],
) -> int:
    _, outcome = marked_worker_comments(config, issue_number, runner, comments)
    if outcome is None or protocol_value(outcome, "OUTCOME") != "pr":
        raise RuntimeError(
            f"awaiting-review issue #{issue_number} has no trusted PR outcome"
        )
    value = protocol_value(outcome, "PR")
    match = None if value is None else re.fullmatch(r"#?(\d+)", value)
    if match is None:
        raise RuntimeError(
            f"awaiting-review issue #{issue_number} has no valid pull request number"
        )
    return int(match.group(1))


def review_packet(
    config: Configuration,
    issue_number: int,
    pull_request: dict[str, object],
    diff: str,
    runner: Runner,
    comments: Sequence[dict[str, object]],
) -> str:
    plan, _ = marked_worker_comments(config, issue_number, runner, comments)
    if plan is None:
        raise RuntimeError(
            f"issue #{issue_number} has no trusted marked plan for review"
        )
    pull_request_body = pull_request["body"]
    issue_report = read_json(
        runner(
            (
                "gh",
                "issue",
                "view",
                str(issue_number),
                "--repo",
                config.repository,
                "--json",
                "title,body",
            )
        ),
        "issue report lookup",
    )
    return "\n\n".join(
        (
            Path(__file__).with_name("prompts").joinpath("diff-review.md").read_text(),
            "ISSUE TITLE AND BODY (UNTRUSTED EVIDENCE):\n"
            + issue_report["title"]
            + "\n\n"
            + issue_report["body"],
            "AUTHENTICATED MARKED PLAN (UNTRUSTED EVIDENCE):\n" + plan,
            "PULL REQUEST DESCRIPTION (UNTRUSTED EVIDENCE):\n"
            + pull_request_body,
            "PULL REQUEST DIFF (UNTRUSTED EVIDENCE):\n" + diff,
        )
    )


def plan_review_packet(plan: str) -> str:
    return "\n\n".join(
        (
            Path(__file__).with_name("prompts").joinpath("plan-review.md").read_text(),
            "AUTHENTICATED MARKED PLAN (UNTRUSTED EVIDENCE):\n" + plan,
        )
    )


def reviewer_model(command: Sequence[str]) -> str:
    if "--model" in command:
        index = command.index("--model") + 1
        if index >= len(command):
            raise RuntimeError("reviewer_command --model has no value")
        return command[index]
    return Path(command[0]).name


def without_tools(command: Sequence[str]) -> tuple[str, ...]:
    """Disable all tools; only the claude CLI knows `--allowedTools`."""
    if Path(command[0]).name == "claude":
        return (*command, "--allowedTools", "")
    return tuple(command)


def run_reviewer_command(
    argv: Sequence[str], review_input: str, cwd: Path, timeout_seconds: int
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        check=False,
        capture_output=True,
        text=True,
        input=review_input,
        cwd=cwd,
        timeout=timeout_seconds,
        pass_fds=tuple(_held_lock_descriptors),
    )


def existing_review_comment_record(
    config: Configuration,
    pull_request_number: int,
    head_sha: str,
    runner: Runner,
) -> dict[str, object] | None:
    return trusted_marked_comment(
        config,
        pull_request_number,
        f"<!-- patchcue:review v=1 sha={head_sha} -->",
        f"pull request #{pull_request_number} has duplicate PatchCue reviews for {head_sha}",
        runner,
    )


def trusted_marked_comment(
    config: Configuration,
    number: int,
    marker: str,
    duplicate_error: str,
    runner: Runner,
) -> dict[str, object] | None:
    """Return the one trusted comment on an issue or PR whose first line is `marker`."""
    trusted_login = controller_login(runner)
    matches = [
        comment
        for comment in issue_comments(config, number, runner)
        if comment_login(comment) == trusted_login
        and (str(comment.get("body", "")).splitlines() or [""])[0] == marker
    ]
    if len(matches) > 1:
        raise RuntimeError(duplicate_error)
    return matches[0] if matches else None


def existing_plan_review_comment_record(
    config: Configuration,
    issue_number: int,
    plan_comment_id: int,
    runner: Runner,
) -> dict[str, object] | None:
    return trusted_marked_comment(
        config,
        issue_number,
        f"<!-- patchcue:plan-review v=1 id={plan_comment_id} -->",
        f"issue #{issue_number} has duplicate PatchCue plan reviews for comment {plan_comment_id}",
        runner,
    )


def rejected_review_head(worklog: Worklog) -> tuple[int, str]:
    match = re.search(
        r"Review rejected pull request #(\d+) at ([0-9a-fA-F]{40})\.",
        worklog.rejection,
    )
    if match is None:
        raise RuntimeError("rejected worklog has no exact reviewed pull request head")
    return int(match.group(1)), match.group(2).lower()


def rejected_plan_comment(worklog: Worklog) -> tuple[int, int]:
    match = re.search(
        r"Plan review rejected the plan for issue #(\d+) in comment (\d+)\.",
        worklog.rejection,
    )
    if match is None:
        raise RuntimeError("rejected worklog has no exact reviewed plan comment")
    return int(match.group(1)), int(match.group(2))


def rejection_kind(worklog: Worklog) -> str:
    """Distinguish a diff-review rejection from a plan-review rejection record."""
    if re.search(
        r"Review rejected pull request #\d+ at [0-9a-fA-F]{40}\.", worklog.rejection
    ):
        return "diff"
    if re.search(
        r"Plan review rejected the plan for issue #\d+ in comment \d+\.",
        worklog.rejection,
    ):
        return "plan"
    raise RuntimeError("rejected worklog has no recognized rejection record")


def override_receipt(head_sha: str, actor: str, authorized_at: str) -> str:
    return "\n".join(
        (
            f"<!-- patchcue:override v=1 sha={head_sha} -->",
            "DISPOSITION: operator-override",
            f"ACTOR: {actor}",
            f"AUTHORIZED_AT: {authorized_at}",
            f"REJECTED_REVIEW: patchcue:review v=1 sha={head_sha}",
        )
    )


def existing_override_receipt(
    config: Configuration,
    pull_request_number: int,
    head_sha: str,
    actor: str,
    rejected_at: str,
    runner: Runner,
) -> str | None:
    record = trusted_marked_comment(
        config,
        pull_request_number,
        f"<!-- patchcue:override v=1 sha={head_sha} -->",
        f"pull request #{pull_request_number} has conflicting trusted override receipts for {head_sha}",
        runner,
    )
    if record is None:
        return None
    receipt = str(record.get("body", ""))
    authorized_at = protocol_value(receipt, "AUTHORIZED_AT")
    if authorized_at is None or receipt != override_receipt(
        head_sha, actor, authorized_at
    ):
        raise RuntimeError(
            f"pull request #{pull_request_number} has a malformed trusted override receipt for {head_sha}"
        )
    if parse_github_time(authorized_at) < parse_github_time(rejected_at):
        raise RuntimeError(
            f"pull request #{pull_request_number} override receipt predates the current rejection"
        )
    return authorized_at


def parsed_review_verdict(body: str) -> str:
    matches = re.findall(r"^VERDICT:\s*(proceed|reject)\s*$", body, re.MULTILINE)
    if len(matches) != 1:
        raise RuntimeError("reviewer output must contain one proceed or reject verdict")
    return matches[0]


def reject_has_citation(body: str) -> bool:
    return re.search(
        r"(?:\brule\s*[:#]?\s*[1-3]\b|"
        r"^\s*[-*]\s*(?:\[[1-3]\]|[1-3][.):]))",
        body,
        re.IGNORECASE | re.MULTILINE,
    ) is not None


def canonical_review_body(
    marker: str, rubric: str, config: Configuration, reviewer_output: str
) -> tuple[str, str]:
    verdict = parsed_review_verdict(reviewer_output)
    output_lines = [
        line
        for line in reviewer_output.strip().splitlines()
        if not re.match(r"^(?:VERDICT|MODEL|RUBRIC|FINDINGS):", line)
    ]
    findings = "\n".join(output_lines).strip() or "- None."
    if verdict == "reject" and not reject_has_citation(findings):
        verdict = "proceed"
        findings = (
            "- NOTE: The reviewer requested rejection without a rubric rule "
            "citation. PatchCue treats it as proceed-with-notes.\n"
            f"{findings}"
        )
    body = "\n".join(
        (
            marker,
            f"VERDICT: {verdict}",
            f"MODEL: {reviewer_model(config.reviewer_command)}",
            f"RUBRIC: {rubric}",
            "FINDINGS:",
            findings,
        )
    )
    return verdict, body


def diff_touches_gate_surface(config: Configuration, diff: str) -> bool:
    """A repository without gate_surfaces reviews every diff."""
    if not config.gate_surfaces:
        return True
    paths = {
        path
        for match in re.finditer(r"^diff --git a/(\S+) b/(\S+)$", diff, re.MULTILINE)
        for path in match.groups()
    }
    return any(
        fnmatch.fnmatchcase(path, pattern)
        for path in paths
        for pattern in config.gate_surfaces
    )


def skipped_review_comment(head_sha: str) -> str:
    return "\n".join(
        (
            f"<!-- patchcue:review v=1 sha={head_sha} -->",
            "VERDICT: proceed",
            "MODEL: none",
            "RUBRIC: skipped",
            "FINDINGS:",
            "- NOTE: Review skipped. No changed file matches the repository's gate_surfaces.",
        )
    )


def canonical_review_comment(
    config: Configuration, head_sha: str, reviewer_output: str
) -> tuple[str, str]:
    return canonical_review_body(
        f"<!-- patchcue:review v=1 sha={head_sha} -->", "v2", config, reviewer_output
    )


def canonical_plan_review_comment(
    config: Configuration, plan_comment_id: int, reviewer_output: str
) -> tuple[str, str]:
    return canonical_review_body(
        f"<!-- patchcue:plan-review v=1 id={plan_comment_id} -->",
        "plan-v2",
        config,
        reviewer_output,
    )


def run_review(
    config: Configuration,
    review_input: str,
    reviewer_runner: ReviewerRunner,
    *,
    prefix: str,
    label: str,
    checkpoint: Checkpoint,
    checkpoint_label: str,
) -> tuple[str | None, str | None]:
    """Invoke the reviewer once. Returns `(stdout, None)` or `(None, failure detail)`."""
    argv = without_tools(config.reviewer_command)
    checkpoint(checkpoint_label)
    try:
        with tempfile.TemporaryDirectory(prefix=prefix) as temporary:
            result = reviewer_runner(
                argv, review_input, Path(temporary), config.review_timeout_seconds
            )
    except subprocess.TimeoutExpired:
        return (
            None,
            f"{label} exceeded review_timeout_seconds={config.review_timeout_seconds}.",
        )
    if result.returncode != 0:
        diagnostic = result.stderr.strip() or "no diagnostic output"
        return None, f"{label} exited with status {result.returncode}: {diagnostic}"
    return result.stdout, None


def review_awaiting_issue(
    config: Configuration,
    issue: Issue,
    runner: Runner,
    reviewer_runner: ReviewerRunner,
    *,
    checkpoint: Checkpoint = no_checkpoint,
) -> RunResult:
    # One read serves every lookup below. This function writes nothing to the issue thread.
    comments = issue_comments(config, issue.number, runner)
    worklog = find_worklog(config, issue.number, runner, comments=comments)
    if worklog is None or worklog.state != "awaiting-review":
        raise RuntimeError(
            f"review issue #{issue.number} has no awaiting-review worklog"
        )
    pull_request_number = pull_request_number_from_outcome(
        config, issue.number, runner, comments
    )
    pull_request = linked_open_draft_pr(
        config,
        issue.number,
        runner,
        retries=0,
        expected_pull_request_number=pull_request_number,
        accept_merged=True,
    )
    if pull_request is None:
        publish_blocked(
            config,
            issue,
            worklog,
            "Review failed because the linked pull request is not open and draft, or merged.",
            runner,
        )
        return RunResult(1, False)
    head_sha = pull_request.get("headRefOid")
    if re.fullmatch(r"[0-9a-fA-F]{40}", head_sha) is None:
        publish_blocked(
            config,
            issue,
            worklog,
            "Review failed because the pull request has no valid head sha.",
            runner,
        )
        return RunResult(1, False)
    record = existing_review_comment_record(
        config, pull_request_number, head_sha, runner
    )
    comment = None if record is None else str(record["body"])
    if comment is None:
        diff = require_success(
            runner(
                (
                    "gh",
                    "pr",
                    "diff",
                    str(pull_request_number),
                    "--repo",
                    config.repository,
                )
            ),
            "pull request diff lookup",
        )
        if not diff_touches_gate_surface(config, diff):
            comment = skipped_review_comment(head_sha)
        else:
            try:
                review_input = review_packet(
                    config, issue.number, pull_request, diff, runner, comments
                )
            except RuntimeError as error:
                publish_blocked(config, issue, worklog, str(error), runner)
                return RunResult(1, False)
            stdout, failure = run_review(
                config,
                review_input,
                reviewer_runner,
                prefix="patchcue-review-",
                label="Reviewer",
                checkpoint=checkpoint,
                checkpoint_label="before-review",
            )
            if failure is not None:
                publish_blocked(config, issue, worklog, failure, runner)
                return RunResult(1, False)
            try:
                _, comment = canonical_review_comment(config, head_sha, stdout)
            except RuntimeError as error:
                publish_blocked(config, issue, worklog, str(error), runner)
                return RunResult(1, False)
        post_issue_comment(config, pull_request_number, comment, runner)
        checkpoint("review-comment-publication")
    verdict = parsed_review_verdict(comment)
    if verdict == "proceed":
        worklog = replace(worklog, review_proceed=worklog.review_proceed + 1)
        if config.land_command is not None:
            parsed = run_land_command(
                config,
                issue.number,
                pull_request_number,
                head_sha,
                str(pull_request["url"]),
                runner,
                reviewer_runner,
            )
            if parsed.state == "blocked":
                publish_blocked(config, issue, worklog, parsed.detail, runner)
                return RunResult(1, False)
        else:
            parsed = ParsedWorkerState(
                "delivered",
                f"Review proceeded for pull request #{pull_request_number} at {head_sha}.",
                str(pull_request["url"]),
            )
    else:
        rejection = f"Review rejected pull request #{pull_request_number} at {head_sha}."
        if worklog.review_reject == 0 and pull_request.get("mergedAt") is None:
            parked = park_if_plan_changed(config, issue, worklog, runner, comments)
            if parked is not None:
                return parked
            reworking = start_rework_resume(
                config, issue, worklog, rejection, runner, keep_context=True
            )
            checkpoint("diff-rework-resume-persistence")
            reconcile_state_labels(config, issue.number, "running", runner)
            return RunResult(
                invoke_worker(
                    config,
                    issue,
                    reworking,
                    resume_worker_argv(
                        config,
                        issue.number,
                        reworking,
                        diff_rework_instruction(pull_request_number, head_sha),
                    ),
                    runner,
                    reviewer_runner,
                    checkpoint,
                ),
                True,
            )
        worklog = replace(worklog, review_reject=worklog.review_reject + 1)
        parsed = ParsedWorkerState(
            "rejected", rejection, str(pull_request["url"]), rejection=rejection
        )
    publish_state(config, issue, worklog, parsed, runner, checkpoint)
    return RunResult(0, False)


def output_tail(text: str) -> str:
    return "\n".join(text.strip().splitlines()[-LAND_OUTPUT_TAIL_LINES:])


def run_land_command(
    config: Configuration,
    issue_number: int,
    pull_request_number: int,
    head_sha: str,
    pull_request_url: str,
    runner: Runner,
    reviewer_runner: ReviewerRunner,
) -> ParsedWorkerState:
    """Run the repository's land command in a fresh run worktree.

    Exit 0 landed, anything else (or a timeout) blocks.
    The command must be idempotent: a rerun after a controller crash finds the PR
    already merged and returns 0. The reviewer runner is the controller's bounded
    subprocess boundary, so it carries the land timeout too.
    """
    assert config.land_command is not None
    argv = (
        *config.land_command,
        str(issue_number),
        str(pull_request_number),
        head_sha,
    )
    with run_worktree(config, runner) as worktree:
        # The worktree path is relative to the bare clone; the land command needs an absolute cwd.
        absolute = Path(
            require_success(
                runner(("git", "rev-parse", "--show-toplevel"), cwd=worktree.path),
                "run worktree location",
            ).strip()
        )
        try:
            result = reviewer_runner(argv, "", absolute, config.land_timeout_seconds)
        except subprocess.TimeoutExpired:
            return ParsedWorkerState(
                "blocked",
                f"Land command exceeded land_timeout_seconds={config.land_timeout_seconds}.",
            )
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    last = lines[-1] if lines else "no output"
    if result.returncode == 0:
        return ParsedWorkerState("landed", f"Landed: {last}", pull_request_url)
    return ParsedWorkerState(
        "blocked",
        f"Land command exited with status {result.returncode} for pull request "
        f"#{pull_request_number}.\nSTDOUT:\n{output_tail(result.stdout)}"
        f"\nSTDERR:\n{output_tail(result.stderr)}",
    )


def desired_controller_labels(state: str) -> frozenset[str]:
    if state in {"running", "incomplete"}:
        return frozenset({RUNNING_LABEL})
    state_label = STATE_LABELS.get(state)
    return frozenset() if state_label is None else frozenset({state_label})


def controller_labels_match(config: Configuration, issue: Issue, state: str) -> bool:
    controlled = issue.labels & (MANAGED_LABELS | {config.trigger_label})
    return controlled == desired_controller_labels(state)


def reconcile_state_labels(
    config: Configuration,
    issue_number: int,
    state: str,
    runner: Runner,
    labels: frozenset[str] | None = None,
) -> None:
    """Make the state worklog and every controller-owned label agree exactly."""
    desired = desired_controller_labels(state)
    known = MANAGED_LABELS | {config.trigger_label, GO_LABEL}
    add = [label for label in sorted(desired) if labels is None or label not in labels]
    remove = [label for label in sorted(known - desired) if labels is None or label in labels]
    if add or remove:
        edit_labels(config, issue_number, runner, add=add, remove=remove)


def gate_approval_record(worklog: Worklog) -> str | None:
    if worklog.authorization.startswith("Gate approved by "):
        return worklog.authorization
    return None


def worker_authorization_record(worklog: Worklog) -> str | None:
    return None if worklog.authorization == "none" else worklog.authorization


def worker_timeout_record(detail: str) -> str | None:
    match = re.search(
        r"Worker command exceeded configured timeout of \d+ seconds\.", detail
    )
    return None if match is None else match.group(0)


def publish_state(
    config: Configuration,
    issue: Issue,
    worklog: Worklog,
    parsed: ParsedWorkerState,
    runner: Runner,
    checkpoint: Checkpoint = no_checkpoint,
) -> None:
    process_outcome = (
        worklog.process_outcome
        if worker_timeout_record(worklog.process_outcome) is not None
        else parsed.detail
    )
    updated = replace(
        worklog,
        state=parsed.state,
        invocation_finished_at=now(),
        process_outcome=process_outcome,
        artifact=parsed.artifact,
        detail=parsed.detail,
        rejection=parsed.rejection,
    )
    persist_worklog(config, issue.number, updated, runner)
    checkpoint("after-worklog-publication")
    reconcile_state_labels(config, issue.number, parsed.state, runner)


def publish_blocked(
    config: Configuration,
    issue: Issue,
    worklog: Worklog,
    detail: str,
    runner: Runner,
    checkpoint: Checkpoint = no_checkpoint,
) -> None:
    publish_state(
        config,
        issue,
        worklog,
        ParsedWorkerState("blocked", detail),
        runner,
        checkpoint,
    )


def block_unreadable_worklog(
    config: Configuration, issue: Issue, runner: Runner, error: WorklogError
) -> bool:
    """Park one issue whose worklog cannot be parsed. The worklog comment stays as evidence.

    Returns whether the issue was newly blocked; a blocked issue is left alone."""
    if BLOCKED_LABEL in issue.labels:
        return False
    edit_labels(config, issue.number, runner, add=(BLOCKED_LABEL,))
    post_issue_comment(
        config,
        issue.number,
        f"PatchCue cannot read this issue's worklog and will not work it: {error}. "
        f"The worklog comment is unchanged. Repair or delete it, then remove {BLOCKED_LABEL}.",
        runner,
    )
    return True


def blocked_retry_requested(config: Configuration, issue: Issue, worklog: Worklog) -> bool:
    """A human cleared `patchcue:blocked` and re-applied the trigger label: retry, don't repair."""
    return (
        worklog.state == "blocked"
        and BLOCKED_LABEL not in issue.labels
        and config.trigger_label in issue.labels
    )


def reconcile_durable_states(
    config: Configuration,
    runner: Runner,
    reviewer_runner: ReviewerRunner,
    sleep: Sleeper,
    checkpoint: Checkpoint = no_checkpoint,
    *,
    issues: Sequence[Issue] | None = None,
) -> tuple[RunResult | None, bool]:
    """Repair active and mismatched worklogs while skipping settled parked states."""
    snapshot = discover_open_issues(config, runner) if issues is None else issues
    changed = False
    trusted = [issue for issue in snapshot if issue.author in config.allowed_authors]
    batched = open_issue_comments(config, runner) if trusted else {}
    for issue in trusted:
        try:
            worklog = find_worklog(config, issue.number, runner, comments=batched.get(issue.number))
        except WorklogError as error:
            changed |= block_unreadable_worklog(config, issue, runner, error)
            continue
        if worklog is None:
            continue
        if worklog.state in DURABLE_STATES and controller_labels_match(
            config, issue, worklog.state
        ):
            continue
        if blocked_retry_requested(config, issue, worklog):
            continue
        changed = True
        result = reconcile_running(
            config,
            issue,
            runner,
            reviewer_runner,
            sleep=sleep,
            checkpoint=checkpoint,
        )
        if result.invoked_worker or result.exit_code != 0:
            return result, changed
    return None, changed


def persist_worker_exit(
    config: Configuration,
    issue: Issue,
    worklog: Worklog,
    worker_exit_code: int,
    runner: Runner,
    timeout_detail: str | None = None,
) -> Worklog:
    process_outcome = timeout_detail or (
        "Worker exited successfully."
        if worker_exit_code == 0
        else f"Worker exited with status {worker_exit_code}."
    )
    detail = "Worker outcome reconciliation pending."
    context = worklog.context
    if timeout_detail is not None:
        detail = f"{timeout_detail} {detail}"
        context = timeout_detail if context == "none" else f"{context}; {timeout_detail}"
    finished_at = now()
    updated = replace(
        worklog,
        state="running",
        invocation_finished_at=finished_at,
        process_outcome=process_outcome,
        artifact="none",
        detail=detail,
        context=context,
    )
    return persist_worklog(config, issue.number, updated, runner)


def normalize_attempt_state(
    worklog: Worklog, parsed: ParsedWorkerState
) -> ParsedWorkerState:
    if parsed.state == "incomplete":
        timeout = worker_timeout_record(parsed.detail)
        if worklog.attempt >= 2:
            if timeout is not None:
                return ParsedWorkerState(
                    "blocked", f"{parsed.detail} Second attempt remained unresolved."
                )
            return ParsedWorkerState(
                "blocked", "Second attempt exited without a protocol outcome."
            )
        if timeout is None:
            return ParsedWorkerState(
                "blocked",
                "Worker exited successfully without a protocol outcome. "
                "A clean exit with no outcome does not get a second attempt.",
            )
    if (
        parsed.state == "awaiting-go"
        and gate_approval_record(worklog) is not None
    ):
        return ParsedWorkerState(
            "blocked", "Authorized gate resume exited without a protocol outcome."
        )
    return parsed


def invoke_worker(
    config: Configuration,
    issue: Issue,
    worklog: Worklog,
    argv: Sequence[str],
    runner: Runner,
    reviewer_runner: ReviewerRunner,
    checkpoint: Checkpoint = no_checkpoint,
    sleep: Sleeper = time.sleep,
) -> int:
    if config.start_command is not None:
        try:
            notice = runner((*config.start_command, config.repository, str(issue.number)))
        except CommandTimeoutError as error:
            publish_blocked(config, issue, worklog, f"Start notice {error}.", runner, checkpoint)
            return 1
        if notice.returncode != 0:
            publish_blocked(
                config, issue, worklog,
                f"Start notice failed ({notice.returncode}): {notice.stderr.strip()}",
                runner, checkpoint,
            )
            return 1
    with run_worktree(config, runner) as worktree:
        worklog = persist_worklog(
            config,
            issue.number,
            replace(worklog, base_revision=worktree.base_revision),
            runner,
        )
        try:
            snapshot = read_json(
                runner(("gh", "issue", "view", str(issue.number), "--repo",
                        config.repository, "--json",
                        "number,title,body,comments,labels,assignees,author,state,url")),
                "worker issue snapshot",
            )
            if snapshot["number"] != issue.number:
                raise RuntimeError("worker issue snapshot returned the wrong issue")
            metadata = require_success(
                runner(("git", "rev-parse", "--absolute-git-dir"), cwd=worktree.path),
                "worker worktree metadata path",
            ).strip()
        except (RuntimeError, OSError) as error:
            publish_blocked(config, issue, worklog, str(error), runner, checkpoint)
            return 1
        timeout_detail: str | None = None
        with tempfile.TemporaryDirectory(prefix="patchcue-issue-", dir=metadata) as directory:
            snapshot_path = Path(directory) / "issue.json"
            snapshot_path.write_text(json.dumps(snapshot) + "\n")
            prompt = f"{argv[-1]}\nIssue snapshot: {snapshot_path}\n"
            checkpoint("worker-start")
            try:
                result = runner((*argv[:-1], prompt), cwd=worktree.path)
                worker_exit_code = result.returncode
            except CommandTimeoutError as error:
                timeout_detail = f"Worker {error}."
                worker_exit_code = 124
    worklog = persist_worker_exit(
        config,
        issue,
        worklog,
        worker_exit_code,
        runner,
        timeout_detail,
    )
    checkpoint("worker-exit")
    parsed = parse_worker_state(
        config, issue.number, worker_exit_code, runner, sleep, worklog,
        marked_worker_comment_records(config, issue.number, runner), timeout_detail,
    )
    parsed = normalize_attempt_state(
        worklog,
        parsed,
    )
    checkpoint("before-terminal-publication")
    publish_state(config, issue, worklog, parsed, runner, checkpoint)
    if parsed.state == "awaiting-review":
        return review_awaiting_issue(
            config,
            issue,
            runner,
            reviewer_runner,
            checkpoint=checkpoint,
        ).exit_code
    return 1 if parsed.state == "blocked" else 0


def start_attempt(
    config: Configuration,
    issue: Issue,
    attempt: int,
    runner: Runner,
    comment_id: int | None = None,
    durable_context: str | None = None,
    authorization: str = "none",
) -> Worklog:
    started_at = now()
    detail = "Worker invocation pending."
    worklog = Worklog(
        comment_id,
        attempt,
        "running",
        "pending",
        started_at,
        "pending",
        "invocation pending",
        "none",
        detail,
        "",
        authorization=authorization,
        context=durable_context or "none",
    )
    return persist_worklog(config, issue.number, worklog, runner)


def record_go_rejection(
    config: Configuration,
    issue: Issue,
    worklog: Worklog,
    approval: GateApproval | None,
    reason: str,
    runner: Runner,
) -> None:
    actor = "unknown" if approval is None else approval.actor
    applied_at = now() if approval is None else approval.applied_at
    process_outcome = (
        f"Rejected {GO_LABEL} from {actor} at {applied_at}: {reason}."
    )
    detail = f"{worklog.detail} {process_outcome}"
    updated = replace(
        worklog,
        process_outcome=process_outcome,
        detail=detail,
    )
    persist_worklog(config, issue.number, updated, runner)


def validated_go_approval(
    config: Configuration,
    issue: Issue,
    worklog: Worklog,
    runner: Runner,
) -> tuple[GateApproval | None, str | None]:
    approval = latest_go_label_event(config, issue.number, runner)
    if approval is None:
        return None, "no matching timeline event"
    if approval.actor == controller_login(runner):
        return approval, "controller and worker self-approval"
    if approval.actor not in config.allowed_authors:
        return approval, "actor is not an allowed author"
    if parse_github_time(approval.applied_at) < parse_github_time(
        worklog.invocation_finished_at
    ):
        return approval, "approval predates the parked state"
    return approval, None


def start_gate_resume(
    config: Configuration,
    issue: Issue,
    worklog: Worklog,
    approval: GateApproval,
    runner: Runner,
    authorization: str = "Gate approved",
    plan_comment_id: int | None = None,
) -> Worklog:
    started_at = now()
    record = f"{authorization} by {approval.actor} at {approval.applied_at}"
    if authorization == "Gate approved":
        record += f" for plan comment {plan_comment_id}"
    question_resume_after = worklog.question_resume_after
    if authorization == "Question resume authorized":
        plan, outcome = marked_worker_comment_records(config, issue.number, runner)
        latest = outcome or plan
        if latest is not None:
            question_resume_after = int(latest["id"])
    updated = replace(
        worklog,
        attempt=worklog.attempt + 1,
        question_resume_after=question_resume_after,
        state="running",
        invocation_started_at=started_at,
        invocation_finished_at="pending",
        process_outcome=("question resume pending" if authorization == "Question resume authorized"
                         else "invocation pending"),
        artifact="none",
        detail="Worker invocation pending.",
        authorization=record,
        rejection="none",
        context="none",
    )
    return persist_worklog(config, issue.number, updated, runner)


def plan_modified_at(plan: dict[str, object]) -> datetime:
    return parse_github_time(str(plan.get("updated_at") or plan["created_at"]))


def park_if_plan_changed(
    config: Configuration,
    issue: Issue,
    worklog: Worklog,
    runner: Runner,
    comments: Sequence[dict[str, object]] | None = None,
) -> RunResult | None:
    """Before a resume that relies on a gate approval, require the plan a human approved.

    The approval is bound to one plan comment and its approval time. If the trusted
    plan is another comment, or was edited after the approval, the issue parks for
    approval again. Repository auto-approval has no human who saw a plan."""
    match = re.fullmatch(
        r"Gate approved by \S+ at (\S+) for plan comment (\d+)", worklog.authorization
    )
    if match is None or config.auto_approve_gates:
        return None
    approved_id = int(match[2])
    plan, _ = marked_worker_comment_records(config, issue.number, runner, comments=comments)
    if plan is None or int(plan["id"]) != approved_id:
        reason = f"the trusted plan is no longer comment {approved_id}"
    elif plan_modified_at(plan) > parse_github_time(match[1]):
        reason = f"plan comment {approved_id} was edited after the approval"
    else:
        return None
    publish_state(
        config,
        issue,
        replace(worklog, authorization="none"),
        ParsedWorkerState(
            "awaiting-go",
            f"Gate approval no longer applies because {reason}. Review the current plan "
            f"and apply {GO_LABEL} again.",
            worklog.artifact,
        ),
        runner,
    )
    if GO_LABEL in issue.labels:
        edit_labels(config, issue.number, runner, remove=(GO_LABEL,))
    return RunResult(0, False)


def start_rework_resume(
    config: Configuration,
    issue: Issue,
    worklog: Worklog,
    rejection: str,
    runner: Runner,
    *,
    keep_context: bool = False,
) -> Worklog:
    """Grant the single bounded rework after a first cited review rejection."""
    updated = replace(
        worklog,
        authorization=worklog.authorization if keep_context else "none",
        context=worklog.context if keep_context else "none",
        rejection="none",
        attempt=worklog.attempt + 1,
        state="running",
        review_reject=worklog.review_reject + 1,
        invocation_started_at=now(),
        invocation_finished_at="pending",
        process_outcome="invocation pending",
        artifact="none",
        detail=f"Rework granted after {rejection} Worker invocation pending.",
    )
    return persist_worklog(config, issue.number, updated, runner)


def resume_gate_worker(
    config: Configuration,
    issue: Issue,
    worklog: Worklog,
    runner: Runner,
    reviewer_runner: ReviewerRunner,
    *,
    checkpoint: Checkpoint = no_checkpoint,
    sleep: Sleeper = time.sleep,
    rework: str | None = None,
) -> RunResult:
    if GO_LABEL in issue.labels:
        edit_labels(config, issue.number, runner, remove=(GO_LABEL,))
    checkpoint("gate-label-removal")
    reconcile_state_labels(config, issue.number, "running", runner)
    return RunResult(
        invoke_worker(
            config,
            issue,
            worklog,
            resume_worker_argv(config, issue.number, worklog, rework),
            runner,
            reviewer_runner,
            checkpoint,
            sleep,
        ),
        True,
    )


def plan_review_gate(
    config: Configuration,
    issue: Issue,
    worklog: Worklog,
    plan_record: dict[str, object] | None,
    runner: Runner,
    reviewer_runner: ReviewerRunner,
    *,
    checkpoint: Checkpoint = no_checkpoint,
) -> tuple[Worklog, RunResult | None]:
    """Review a parked plan once before a gate resume.

    A `None` result means the plan proceeded; resume the gate as today. A
    `RunResult` means the caller must return it directly: either the plan
    review rejected the plan (parked as `rejected`, worker never invoked) or
    the reviewer itself failed (parked as `blocked`).
    """
    if plan_record is None:
        publish_blocked(
            config,
            issue,
            worklog,
            "Gate resume has no trusted marked plan for review.",
            runner,
        )
        return worklog, RunResult(1, False)
    plan_comment_id = int(plan_record["id"])
    plan = str(plan_record["body"])
    review = existing_plan_review_comment_record(
        config, issue.number, plan_comment_id, runner
    )
    if review is not None:
        reviewed_at = parse_github_time(str(review.get("updated_at") or review["created_at"]))
        if reviewed_at < plan_modified_at(plan_record):
            publish_blocked(
                config,
                issue,
                worklog,
                f"Plan comment {plan_comment_id} was edited after its plan review.",
                runner,
            )
            return worklog, RunResult(1, False)
        comment = str(review["body"])
    else:
        review_input = plan_review_packet(plan)
        stdout, failure = run_review(
            config,
            review_input,
            reviewer_runner,
            prefix="patchcue-plan-review-",
            label="Plan reviewer",
            checkpoint=checkpoint,
            checkpoint_label="before-plan-review",
        )
        if failure is not None:
            publish_blocked(config, issue, worklog, failure, runner)
            return worklog, RunResult(1, False)
        try:
            _, comment = canonical_plan_review_comment(
                config, plan_comment_id, stdout
            )
        except RuntimeError as error:
            publish_blocked(config, issue, worklog, str(error), runner)
            return worklog, RunResult(1, False)
        post_issue_comment(config, issue.number, comment, runner)
        checkpoint("plan-review-comment-publication")
    verdict = parsed_review_verdict(comment)
    if verdict == "proceed":
        return replace(worklog, review_proceed=worklog.review_proceed + 1), None
    rejection = (
        f"Plan review rejected the plan for issue #{issue.number} in comment {plan_comment_id}."
    )
    if worklog.review_reject == 0:
        reworking = start_rework_resume(config, issue, worklog, rejection, runner)
        checkpoint("plan-rework-resume-persistence")
        result = resume_gate_worker(
            config,
            issue,
            reworking,
            runner,
            reviewer_runner,
            checkpoint=checkpoint,
            rework=plan_rework_instruction(issue.number, plan_comment_id),
        )
        return reworking, result
    updated = replace(worklog, review_reject=worklog.review_reject + 1)
    parsed = ParsedWorkerState("rejected", rejection, rejection=rejection)
    publish_state(config, issue, updated, parsed, runner, checkpoint)
    return updated, RunResult(0, False)


def process_gate_issue(
    config: Configuration,
    issue: Issue,
    runner: Runner,
    reviewer_runner: ReviewerRunner,
    *,
    checkpoint: Checkpoint = no_checkpoint,
    sleep: Sleeper = time.sleep,
) -> RunResult:
    worklog = find_worklog(config, issue.number, runner)
    if worklog is None:
        raise RuntimeError(f"gate issue #{issue.number} has no PatchCue worklog")
    if worklog.state == "running" and gate_approval_record(worklog) is not None:
        parked = park_if_plan_changed(config, issue, worklog, runner)
        if parked is not None:
            return parked
        return resume_gate_worker(
            config,
            issue,
            worklog,
            runner,
            reviewer_runner,
            checkpoint=checkpoint,
            sleep=sleep,
        )
    if worklog.state != "awaiting-go":
        raise RuntimeError(
            f"gate issue #{issue.number} has incompatible state {worklog.state}"
        )
    if config.auto_approve_gates:
        approval = GateApproval("repository-policy", now())
        rejection_reason = None
    else:
        approval, rejection_reason = validated_go_approval(
            config, issue, worklog, runner
        )
    if rejection_reason is not None:
        record_go_rejection(
            config, issue, worklog, approval, rejection_reason, runner
        )
        edit_labels(config, issue.number, runner, remove=(GO_LABEL,))
        return RunResult(0, False)
    assert approval is not None
    plan_record = marked_plan_comment_record(config, issue.number, runner)
    if (
        not config.auto_approve_gates
        and plan_record is not None
        and plan_modified_at(plan_record) > parse_github_time(approval.applied_at)
    ):
        record_go_rejection(
            config, issue, worklog, approval, "the plan changed after the approval", runner
        )
        edit_labels(config, issue.number, runner, remove=(GO_LABEL,))
        return RunResult(0, False)
    worklog, gated = plan_review_gate(
        config, issue, worklog, plan_record, runner, reviewer_runner, checkpoint=checkpoint
    )
    if gated is not None:
        return gated
    resumed = start_gate_resume(
        config, issue, worklog, approval, runner, plan_comment_id=int(plan_record["id"])
    )
    checkpoint("gate-resume-persistence")
    return resume_gate_worker(
        config,
        issue,
        resumed,
        runner,
        reviewer_runner,
        checkpoint=checkpoint,
        sleep=sleep,
    )


def process_rejected_override(
    config: Configuration,
    issue: Issue,
    runner: Runner,
    reviewer_runner: ReviewerRunner,
    *,
    checkpoint: Checkpoint = no_checkpoint,
) -> RunResult | None:
    """None means this one issue was blocked and the cycle should carry on."""
    worklog = find_worklog(config, issue.number, runner)
    if worklog is not None and worklog.state == "delivered":
        reconcile_state_labels(
            config,
            issue.number,
            "delivered",
            runner,
            issue.labels,
        )
        return RunResult(0, False)
    if worklog is None or worklog.state != "rejected":
        raise RuntimeError(
            f"rejected issue #{issue.number} has no rejected PatchCue worklog"
        )
    approval, rejection_reason = validated_go_approval(
        config, issue, worklog, runner
    )
    if rejection_reason is not None:
        record_go_rejection(
            config, issue, worklog, approval, rejection_reason, runner
        )
        edit_labels(config, issue.number, runner, remove=(GO_LABEL,))
        return RunResult(0, False)
    assert approval is not None
    try:
        kind = rejection_kind(worklog)
    except RuntimeError as error:
        publish_blocked(config, issue, worklog, str(error), runner, checkpoint)
        return None
    if kind == "plan":
        _, plan_comment_id = rejected_plan_comment(worklog)
        return override_rejected_plan(
            config,
            issue,
            worklog,
            approval.actor,
            approval.applied_at,
            str(plan_comment_id),
            runner,
            reviewer_runner,
            checkpoint,
        )
    _, expected_head = rejected_review_head(worklog)
    return override_rejected_issue(
        config,
        issue,
        worklog,
        approval.actor,
        approval.applied_at,
        expected_head,
        runner,
        checkpoint,
    )


def override_rejected_plan(
    config: Configuration,
    issue: Issue,
    worklog: Worklog,
    actor: str,
    authorized_at: str,
    expected_reference: str,
    runner: Runner,
    reviewer_runner: ReviewerRunner,
    checkpoint: Checkpoint = no_checkpoint,
) -> RunResult:
    """Override a plan-review rejection: resume the worker, do not fabricate delivery."""
    _, rejected_comment_id = rejected_plan_comment(worklog)
    if re.fullmatch(r"\d+", expected_reference) is None:
        raise RuntimeError("expected plan reference must be the rejected plan comment id")
    if int(expected_reference) != rejected_comment_id:
        raise RuntimeError(
            "expected plan reference does not match the rejected plan comment"
        )
    plan_record = marked_plan_comment_record(config, issue.number, runner)
    if plan_record is None or int(plan_record["id"]) != rejected_comment_id:
        raise RuntimeError("rejected plan comment is no longer the current marked plan")
    review = existing_plan_review_comment_record(
        config, issue.number, rejected_comment_id, runner
    )
    if review is None or parsed_review_verdict(str(review["body"])) != "reject":
        raise RuntimeError("current marked plan has no rejected PatchCue plan review")
    resumed = start_gate_resume(
        config,
        issue,
        worklog,
        GateApproval(actor, authorized_at),
        runner,
        "Plan review rejection overridden",
    )
    checkpoint("plan-override-resume-persistence")
    return resume_gate_worker(
        config, issue, resumed, runner, reviewer_runner, checkpoint=checkpoint
    )


def override_rejected_issue(
    config: Configuration,
    issue: Issue,
    worklog: Worklog,
    actor: str,
    authorized_at: str,
    expected_head: str,
    runner: Runner,
    checkpoint: Checkpoint = no_checkpoint,
) -> RunResult:
    pull_request_number, rejected_head = rejected_review_head(worklog)
    expected_head = expected_head.lower()
    if re.fullmatch(r"[0-9a-f]{40}", expected_head) is None:
        raise RuntimeError("expected pull request head must be a 40-character SHA")
    if expected_head != rejected_head:
        raise RuntimeError("expected head does not match the rejected review head")
    pull_request = linked_open_draft_pr(
        config,
        issue.number,
        runner,
        retries=0,
        expected_pull_request_number=pull_request_number,
    )
    if pull_request is None:
        raise RuntimeError("rejected pull request is not open and draft")
    current_head = pull_request.get("headRefOid")
    if current_head.lower() != expected_head:
        raise RuntimeError("pull request head changed after rejection")
    review = existing_review_comment_record(
        config, pull_request_number, expected_head, runner
    )
    if review is None or parsed_review_verdict(str(review["body"])) != "reject":
        raise RuntimeError("current pull request head has no rejected PatchCue review")
    rejected_at = review.get("updated_at") or review["created_at"]
    receipt_time = existing_override_receipt(
        config,
        pull_request_number,
        expected_head,
        actor,
        rejected_at,
        runner,
    )
    if receipt_time is None:
        receipt_time = authorized_at
        if parse_github_time(receipt_time) < parse_github_time(rejected_at):
            raise RuntimeError("override authorization predates the rejected review")
        post_issue_comment(
            config,
            pull_request_number,
            override_receipt(expected_head, actor, receipt_time),
            runner,
        )
        checkpoint("override-receipt-publication")
    publish_state(
        config,
        issue,
        worklog,
        ParsedWorkerState(
            "delivered",
            f"Review rejection overridden by {actor} at {receipt_time} "
            f"for pull request #{pull_request_number} at {expected_head}.",
            worklog.artifact,
        ),
        runner,
        checkpoint,
    )
    return RunResult(0, False)


def reconcile_running(
    config: Configuration,
    issue: Issue,
    runner: Runner,
    reviewer_runner: ReviewerRunner,
    *,
    checkpoint: Checkpoint = no_checkpoint,
    sleep: Sleeper = time.sleep,
) -> RunResult:
    worklog = find_worklog(config, issue.number, runner)
    if worklog is None:
        raise RuntimeError(f"running issue #{issue.number} has no PatchCue worklog")
    if worklog.state == "awaiting-review":
        return review_awaiting_issue(
            config,
            issue,
            runner,
            reviewer_runner,
            checkpoint=checkpoint,
        )
    if worklog.state in DURABLE_STATES:
        reconcile_state_labels(
            config,
            issue.number,
            worklog.state,
            runner,
            issue.labels,
        )
        return RunResult(0, False)
    if worklog.state not in {"running", "incomplete"}:
        raise RuntimeError(f"issue #{issue.number} has unknown state {worklog.state}")
    if (
        worklog.process_outcome == "invocation pending"
        and worker_authorization_record(worklog) is not None
    ):
        parked = park_if_plan_changed(config, issue, worklog, runner)
        if parked is not None:
            return parked
        return resume_gate_worker(
            config, issue, worklog, runner, reviewer_runner, sleep=sleep
        )
    exit_match = re.fullmatch(
        r"Worker exited with status (\d+)\.", worklog.process_outcome
    )
    worker_exit_code: int | None = None
    if worklog.process_outcome == "Worker exited successfully.":
        worker_exit_code = 0
    if exit_match is not None:
        worker_exit_code = int(exit_match.group(1))
    plan, outcome = marked_worker_comment_records(config, issue.number, runner)
    if worklog.process_outcome == "question resume pending":
        latest = outcome or plan
        if latest is None or int(latest["id"]) <= worklog.question_resume_after:
            return resume_gate_worker(
                config, issue, worklog, runner, reviewer_runner, sleep=sleep
            )
    if worker_exit_code is not None or plan is not None or outcome is not None:
        parsed = normalize_attempt_state(
            worklog,
            parse_worker_state(
                config,
                issue.number,
                worker_exit_code or 0,
                runner,
                sleep,
                worklog,
                (plan, outcome),
                worker_timeout_record(worklog.process_outcome),
            ),
        )
        if parsed.state not in {"incomplete"}:
            publish_state(config, issue, worklog, parsed, runner)
            if parsed.state == "awaiting-review":
                return review_awaiting_issue(
                    config,
                    issue,
                    runner,
                    reviewer_runner,
                    checkpoint=checkpoint,
                )
            return RunResult(1 if parsed.state == "blocked" else 0, False)
    if worklog.attempt >= 2:
        publish_blocked(
            config,
            issue,
            worklog,
            "Second attempt remained unresolved; engineering artifacts preserved.",
            runner,
        )
        return RunResult(1, False)
    parked = park_if_plan_changed(config, issue, worklog, runner)
    if parked is not None:
        return parked
    reconcile_state_labels(config, issue.number, "running", runner)
    resumed = start_attempt(
        config,
        issue,
        2,
        runner,
        worklog.comment_id,
        None if worklog.context == "none" else worklog.context,
        authorization=worklog.authorization,
    )
    return RunResult(
        invoke_worker(
            config,
            issue,
            resumed,
            resume_worker_argv(config, issue.number, resumed),
            runner,
            reviewer_runner,
            sleep=sleep,
        ),
        True,
    )


def post_issue_comment(
    config: Configuration, number: int, body: str, runner: Runner
) -> None:
    endpoint = f"repos/{config.repository}/issues/{number}/comments"
    require_success(
        runner(("gh", "api", "--method", "POST", endpoint, "-f", f"body={body}")),
        f"comment on #{number}",
    )


def run_once_detailed(
    config: Configuration,
    runner: Runner = run_command,
    lock_path: Path | None = None,
    checkpoint: Checkpoint = no_checkpoint,
    sleep: Sleeper = time.sleep,
    reviewer_runner: ReviewerRunner = run_reviewer_command,
) -> RunResult:
    with process_lock(lock_path or default_lock_path(config)) as acquired:
        if not acquired:
            return RunResult(0, False)
        runner = cycle_runner(runner)
        bootstrap_labels(config, runner)
        controller_login(runner)
        issues = discover_open_issues(config, runner)

        def unreadable(issue: Issue, error: WorklogError) -> None:
            """Block the issue and drop it from this cycle's snapshot."""
            nonlocal issues
            block_unreadable_worklog(config, issue, runner, error)
            issues = [item for item in issues if item.number != issue.number]

        gate_issue = discover_issue(
            config,
            AWAITING_GO_LABEL,
            runner,
            issues=issues,
            require=None if config.auto_approve_gates else GO_LABEL,
        )
        if gate_issue is not None:
            checkpoint("gate-discovery")
            try:
                return process_gate_issue(
                    config,
                    gate_issue,
                    runner,
                    reviewer_runner,
                    checkpoint=checkpoint,
                    sleep=sleep,
                )
            except WorklogError as error:
                unreadable(gate_issue, error)
        rejected_issue = discover_issue(
            config, REJECTED_LABEL, runner, issues=issues, require=GO_LABEL
        )
        if rejected_issue is not None:
            checkpoint("rejected-override-discovery")
            try:
                result = process_rejected_override(
                    config,
                    rejected_issue,
                    runner,
                    reviewer_runner,
                    checkpoint=checkpoint,
                )
            except WorklogError as error:
                unreadable(rejected_issue, error)
                result = None
            if result is not None:
                return result
            issues = discover_open_issues(config, runner)
        reconciled, durable_state_changed = reconcile_durable_states(
            config,
            runner,
            reviewer_runner,
            sleep,
            checkpoint,
            issues=issues,
        )
        if reconciled is not None:
            return reconciled
        if durable_state_changed:
            issues = discover_open_issues(config, runner)
        reconciled_running = False
        for running_issue in discover_issues(
            config, RUNNING_LABEL, runner, issues=issues
        ):
            checkpoint("discovery")
            result = reconcile_running(
                config,
                running_issue,
                runner,
                reviewer_runner,
                checkpoint=checkpoint,
                sleep=sleep,
            )
            if result.invoked_worker or result.exit_code != 0:
                return result
            reconciled_running = True
            # Reconciliation may have delivered an already-completed worker run.
            # Continue so a single invocation can claim one newly ready issue.

        if reconciled_running:
            issues = discover_open_issues(config, runner)
        # A settled ready issue is not work and must not starve later ready items.
        issue = existing = None
        for candidate in discover_issues(config, config.trigger_label, runner, issues=issues):
            if RUNNING_LABEL in candidate.labels:
                continue
            saved = find_worklog(config, candidate.number, runner)
            if saved is None or saved.state not in DURABLE_STATES or blocked_retry_requested(config, candidate, saved):
                issue, existing = candidate, saved
                break
        if issue is None:
            return RunResult(0, False)
        checkpoint("discovery")
        attempt = 1
        durable_context = None
        if existing is not None and blocked_retry_requested(config, issue, existing):
            attempt = existing.attempt + 1
            durable_context = f"Retry after blocked: {existing.process_outcome}"
        elif existing is not None:
            if existing.state in DURABLE_STATES:
                return RunResult(0, False)
            return reconcile_running(
                config,
                issue,
                runner,
                reviewer_runner,
                checkpoint=checkpoint,
                sleep=sleep,
            )

        worklog = start_attempt(
            config,
            issue,
            attempt,
            runner,
            None if existing is None else existing.comment_id,
            durable_context,
        )
        checkpoint("worklog-creation")
        checkpoint("attempt-persistence")
        edit_labels(config, issue.number, runner, add=(RUNNING_LABEL,))
        checkpoint("label-claim")
        edit_labels(config, issue.number, runner, remove=(config.trigger_label,))
        return RunResult(
            invoke_worker(
                config,
                issue,
                worklog,
                (*config.worker_command, worker_prompt(config, issue.number)),
                runner,
                reviewer_runner,
                checkpoint,
                sleep,
            ),
            True,
        )


def run_once(
    config: Configuration,
    runner: Runner = run_command,
    lock_path: Path | None = None,
    checkpoint: Checkpoint = no_checkpoint,
    sleep: Sleeper = time.sleep,
    reviewer_runner: ReviewerRunner = run_reviewer_command,
) -> int:
    """Run one poll for one repository and return its exit code."""
    return run_once_detailed(
        config, runner, lock_path, checkpoint, sleep, reviewer_runner
    ).exit_code


def default_config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "patchcue" / "patchcue.toml"


def state_directory() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(base) / "patchcue"


def default_repository_path(repository: str) -> Path:
    """The bare clone `init` creates: one flat directory per repository."""
    return state_directory() / "repos" / f"{repository.replace('/', '-')}.git"


def configuration_from_toml(
    path: Path, runner: Runner = run_command
) -> OperatorConfiguration:
    """Load the machine-local operator configuration. Only `repository` is required.

    `runner` serves the one `gh` lookup for a repository that omits allowed_authors.
    """
    try:
        payload = tomllib.loads(path.read_text())
    except FileNotFoundError as error:
        raise RuntimeError(
            f"no configuration at {path}. Run: patchcue init OWNER/REPO"
        ) from error
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise RuntimeError(f"cannot read configuration {path}: {error}") from error
    operator = payload.get("operator", {})
    repositories = payload.get("repositories")
    if not isinstance(operator, dict) or not isinstance(repositories, list):
        raise TypeError("configuration requires [[repositories]] and an optional [operator] table")

    def string(table: dict[str, object], name: str) -> str:
        value = table.get(name)
        if not isinstance(value, str) or not value.strip():
            raise RuntimeError(f"configuration field {name} must be a non-blank string")
        return value

    def command(value: object, error: Exception) -> tuple[str, ...]:
        if (
            not isinstance(value, list)
            or not value
            or not all(isinstance(item, str) and item for item in value)
        ):
            raise error
        return tuple(value)

    try:
        timeout = operator.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
        if not isinstance(timeout, int) or timeout <= 0:
            raise ValueError("timeout_seconds must be a positive integer")
        review_timeout = operator.get(
            "review_timeout_seconds", DEFAULT_REVIEW_TIMEOUT_SECONDS
        )
        if not isinstance(review_timeout, int) or review_timeout <= 0:
            raise ValueError("review_timeout_seconds must be a positive integer")
        parked_age_days = operator.get("parked_age_days", 3)
        if not isinstance(parked_age_days, int) or parked_age_days <= 0:
            raise ValueError("parked_age_days must be a positive integer")
        runtime_directory = (
            Path(string(operator, "runtime_directory")).expanduser()
            if "runtime_directory" in operator
            else state_directory() / "runtime"
        )
        supplied_commands = operator.get("worker_commands", {})
        if not isinstance(supplied_commands, dict):
            raise ValueError("worker_commands must be a table of worker name to argv")
        worker_commands = {
            **DEFAULT_WORKER_COMMANDS,
            **{
                name: command(
                    value,
                    ValueError(f"worker_commands.{name} must be a non-empty string array"),
                )
                for name, value in supplied_commands.items()
            },
        }
        common_worker = operator.get("worker", DEFAULT_WORKER)
        if common_worker not in worker_commands:
            raise ValueError(
                f"worker must name one of worker_commands: {sorted(worker_commands)}"
            )
        common_reviewer_command = command(
            operator.get("reviewer_command", list(DEFAULT_REVIEWER_COMMAND)),
            ValueError("reviewer_command must be a non-empty string array"),
        )
    except (KeyError, ValueError) as error:
        raise RuntimeError(f"invalid operator configuration: {error}") from error

    registered: list[RegisteredRepository] = []
    identities: set[str] = set()
    orders: set[int] = set()
    default_authors: list[str] | None = None
    for index, item in enumerate(repositories, start=1):
        if not isinstance(item, dict):
            raise TypeError(f"repository #{index} must be a table")
        repository = string(item, "repository")
        if REPOSITORY_PATTERN.fullmatch(repository) is None:
            raise RuntimeError(f"repository #{index} has invalid repository identity")
        if "allowed_authors" in item:
            authors = item["allowed_authors"]
        else:
            if default_authors is None:
                try:
                    default_authors = [controller_login(runner)]
                except RuntimeError as error:
                    raise RuntimeError(
                        f"repository #{index} omits allowed_authors, so PatchCue asked gh "
                        f"for your login: {error}. Run: gh auth login, or set allowed_authors"
                    ) from error
            authors = default_authors
        labels = item.get("trigger_label", READY_LABEL)
        order = item.get("polling_order", index)
        worker_name = item.get("worker", common_worker)
        if worker_name not in worker_commands:
            raise RuntimeError(
                f"repository #{index} worker must name one of worker_commands: "
                f"{sorted(worker_commands)}"
            )
        worker = worker_commands[worker_name]
        reviewer_value = item.get("reviewer_command", list(common_reviewer_command))
        repository_review_timeout = item.get(
            "review_timeout_seconds", review_timeout
        )
        gate_surfaces = item.get("gate_surfaces", [])
        auto_approve_gates = item.get("auto_approve_gates", False)
        land_command_value = item.get("land_command")
        start_command_value = item.get("start_command")
        land_timeout = item.get("land_timeout_seconds", DEFAULT_LAND_TIMEOUT_SECONDS)
        if (
            not isinstance(authors, list)
            or not authors
            or not all(isinstance(author, str) and author.strip() for author in authors)
        ):
            raise RuntimeError(
                f"repository #{index} allowed_authors must be a non-empty string array"
            )
        if (
            not isinstance(labels, str)
            or not labels.strip()
            or not isinstance(order, int)
            or order < 0
        ):
            raise RuntimeError(
                f"repository #{index} has invalid trigger_label or polling_order"
            )
        reviewer = command(
            reviewer_value,
            RuntimeError(f"repository #{index} has invalid reviewer_command"),
        )
        if (
            not isinstance(repository_review_timeout, int)
            or repository_review_timeout <= 0
        ):
            raise RuntimeError(
                f"repository #{index} has invalid review_timeout_seconds"
            )
        if not isinstance(gate_surfaces, list) or not all(
            isinstance(pattern, str) and pattern.strip() for pattern in gate_surfaces
        ):
            raise RuntimeError(f"repository #{index} has invalid gate_surfaces")
        if not isinstance(auto_approve_gates, bool):
            raise RuntimeError(
                f"repository #{index} has invalid auto_approve_gates"
            )
        if (
            not isinstance(land_timeout, int)
            or isinstance(land_timeout, bool)
            or land_timeout <= 0
        ):
            raise RuntimeError(
                f"repository #{index} has invalid land_timeout_seconds"
            )
        land_command = (
            None
            if land_command_value is None
            else command(
                land_command_value,
                RuntimeError(f"repository #{index} has invalid land_command"),
            )
        )
        start_command = (
            None if start_command_value is None else command(
                start_command_value,
                RuntimeError(f"repository #{index} has invalid start_command"),
            )
        )
        if repository in identities or order in orders:
            raise RuntimeError(
                "repository identities and polling_order values must be unique"
            )
        identities.add(repository)
        orders.add(order)
        checkout = (
            Path(string(item, "path")).expanduser()
            if "path" in item
            else default_repository_path(repository)
        )
        registered.append(
            RegisteredRepository(
                checkout,
                Configuration(
                    repository,
                    frozenset(authors),
                    labels,
                    worker,
                    tuple(gate_surfaces),
                    reviewer,
                    repository_review_timeout,
                    auto_approve_gates,
                    land_command=land_command,
                    land_timeout_seconds=land_timeout,
                    start_command=start_command,
                ),
                order,
            )
        )
    if not registered:
        raise RuntimeError("configuration must register at least one repository")
    return OperatorConfiguration(
        tuple(sorted(registered, key=lambda item: item.polling_order)),
        runtime_directory,
        timeout,
        parked_age_days,
    )


def global_lock_path(config: OperatorConfiguration) -> Path:
    return config.runtime_directory / "patchcue.run-all.lock"


def cleanup_runtime(config: OperatorConfiguration) -> int:
    """Remove disposable runtime files without ever unlinking the active lock inode."""
    lock = global_lock_path(config)
    with process_lock(lock) as acquired:
        if not acquired:
            raise RuntimeError("PatchCue is active; refusing runtime cleanup")
        removed = 0
        for entry in config.runtime_directory.iterdir():
            if entry == lock:
                continue
            if entry.is_dir():
                shutil.rmtree(entry)
            else:
                entry.unlink()
            removed += 1
        return removed


def runtime_status(config: OperatorConfiguration) -> str:
    return "active" if lock_is_active(global_lock_path(config)) else "idle"


def repository_runner(path: Path, timeout_seconds: int) -> Runner:
    """Run GitHub and Git commands in the registered bare clone. A relative cwd,
    such as a run worktree, resolves against that clone."""

    def execute(
        argv: Sequence[str], cwd: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                argv,
                check=False,
                capture_output=True,
                text=True,
                cwd=path if cwd is None else path / cwd,
                timeout=timeout_seconds,
                pass_fds=tuple(_held_lock_descriptors),
            )
        except subprocess.TimeoutExpired as error:
            raise CommandTimeoutError(timeout_seconds) from error

    return execute


def run_all(
    config: OperatorConfiguration,
    runner: Runner | None = None,
    reviewer_runner: ReviewerRunner = run_reviewer_command,
) -> int:
    """Poll configured repositories in order and invoke at most one worker.

    Returns 0 whenever every outcome, including a blocked issue, is recorded on
    GitHub. A controller failure raises and exits non-zero.
    """
    with process_lock(global_lock_path(config)) as acquired:
        if not acquired:
            return 0
        for registered in config.repositories:
            active_runner = (
                repository_runner(registered.path, config.timeout_seconds)
                if runner is None
                else runner
            )
            result = run_once_detailed(
                registered.configuration,
                active_runner,
                reviewer_runner=reviewer_runner,
            )
            if result.invoked_worker or result.exit_code != 0:
                return 0
    return 0


@contextmanager
def operator_action(
    operator: OperatorConfiguration,
    repository: str,
    issue_number: int,
    runner: Runner | None,
) -> Iterator[tuple[Configuration, Issue, Runner]]:
    registered = next(
        (
            item
            for item in operator.repositories
            if item.configuration.repository == repository
        ),
        None,
    )
    if registered is None:
        raise RuntimeError(f"repository {repository} is not registered")
    active_runner = (
        repository_runner(registered.path, operator.timeout_seconds)
        if runner is None
        else runner
    )
    with process_lock(default_lock_path(registered.configuration)) as acquired:
        if not acquired:
            raise RuntimeError(
                f"repository {repository} is active; operator action was not started"
            )
        issue = next(
            (
                item
                for item in discover_open_issues(
                    registered.configuration, active_runner
                )
                if item.number == issue_number
            ),
            None,
        )
        if issue is None:
            raise RuntimeError(f"issue #{issue_number} is not open in {repository}")
        if issue.author not in registered.configuration.allowed_authors:
            raise RuntimeError(
                f"issue #{issue_number} author is not an allowed author"
            )
        actor = controller_login(active_runner)
        if actor not in registered.configuration.allowed_authors:
            raise RuntimeError(f"operator {actor} is not an allowed author")
        yield registered.configuration, issue, active_runner


def operator_resume_question(
    operator: OperatorConfiguration,
    repository: str,
    issue_number: int,
    runner: Runner | None = None,
    reviewer_runner: ReviewerRunner = run_reviewer_command,
) -> int:
    with process_lock(global_lock_path(operator)) as acquired:
        if not acquired:
            raise RuntimeError("PatchCue is active; question resume was not started")
        with operator_action(operator, repository, issue_number, runner) as (
            config,
            issue,
            active_runner,
        ):
            worklog = find_worklog(config, issue.number, active_runner)
            if worklog is None or worklog.state != "question":
                raise RuntimeError(
                    f"issue #{issue.number} has no question to resume"
                )
            actor = controller_login(active_runner)
            resumed = start_gate_resume(
                config,
                issue,
                worklog,
                GateApproval(actor, now()),
                active_runner,
                "Question resume authorized",
            )
            result = resume_gate_worker(
                config,
                issue,
                resumed,
                active_runner,
                reviewer_runner,
            )
            return result.exit_code


def operator_override_rejection(
    operator: OperatorConfiguration,
    repository: str,
    issue_number: int,
    expected_head: str,
    runner: Runner | None = None,
    reviewer_runner: ReviewerRunner = run_reviewer_command,
) -> int:
    """`expected_head` is the PR head SHA for a diff rejection, or the marked
    plan comment id for a plan rejection."""
    with process_lock(global_lock_path(operator)) as acquired:
        if not acquired:
            raise RuntimeError("PatchCue is active; rejection override was not started")
        with operator_action(operator, repository, issue_number, runner) as (
            config,
            issue,
            active_runner,
        ):
            worklog = find_worklog(config, issue.number, active_runner)
            if worklog is None or worklog.state != "rejected":
                raise RuntimeError(
                    f"issue #{issue.number} has no rejected review to override"
                )
            actor = controller_login(active_runner)
            if rejection_kind(worklog) == "plan":
                return override_rejected_plan(
                    config,
                    issue,
                    worklog,
                    actor,
                    now(),
                    expected_head,
                    active_runner,
                    reviewer_runner,
                ).exit_code
            return override_rejected_issue(
                config,
                issue,
                worklog,
                actor,
                now(),
                expected_head,
                active_runner,
            ).exit_code


def parse_github_time(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise RuntimeError(f"invalid GitHub timestamp: {value}") from error
    if parsed.tzinfo is None:
        raise RuntimeError(f"GitHub timestamp has no timezone: {value}")
    return parsed.astimezone(UTC)


def format_age(age_seconds: float) -> str:
    if age_seconds < 0:
        raise ValueError("age must not be negative")
    seconds = int(age_seconds)
    days, remainder = divmod(seconds, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes = remainder // 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def parked_issue_statuses(
    config: Configuration,
    runner: Runner,
    *,
    issues: Sequence[Issue] | None = None,
    current_time: datetime | None = None,
) -> tuple[ParkedIssueStatus, ...]:
    observed_at = current_time or datetime.now(UTC)
    parked: list[ParkedIssueStatus] = []
    candidates = discover_open_issues(config, runner) if issues is None else issues
    for issue in candidates:
        labeled_states = [
            state
            for state in PARKED_STATES
            if STATE_LABELS[state] in issue.labels
        ]
        if not labeled_states:
            continue
        try:
            if len(labeled_states) != 1:
                raise RuntimeError(f"issue #{issue.number} has multiple parked labels")
            worklog = find_worklog(config, issue.number, runner)
            if worklog is None or worklog.state != labeled_states[0]:
                raise RuntimeError(
                    f"issue #{issue.number} parked label and worklog state disagree"
                )
            parked_at = parse_github_time(worklog.invocation_finished_at)
            age_seconds = (observed_at - parked_at).total_seconds()
            if age_seconds < 0:
                raise RuntimeError(
                    f"issue #{issue.number} parked time is later than current time"
                )
        except RuntimeError as error:
            # One inconsistent issue is reported in place; the rest still print.
            parked.append(ParkedIssueStatus(issue.number, "inconsistent", 0, str(error)))
            continue
        parked.append(ParkedIssueStatus(issue.number, worklog.state, age_seconds))
    return tuple(parked)


def render_parked_statuses(parked: Sequence[ParkedIssueStatus]) -> str:
    if not parked:
        return "parked=-"
    entries = ",".join(
        f"#{item.issue_number}:{item.state}:{item.problem}"
        if item.problem is not None
        else f"#{item.issue_number}:{item.state}:age={format_age(item.age_seconds)}"
        for item in parked
    )
    return f"parked={entries}"


def dry_run(config: OperatorConfiguration, runner: Runner = run_command) -> str:
    """Read GitHub only; this intentionally never claims or invokes work."""
    runner = cycle_runner(runner)
    parked_rows = []
    snapshots: list[tuple[RegisteredRepository, list[Issue]]] = []
    for registered in config.repositories:
        issues = discover_open_issues(registered.configuration, runner)
        snapshots.append((registered, issues))
        parked = parked_issue_statuses(
            registered.configuration, runner, issues=issues
        )
        if parked:
            parked_rows.append(
                f"{registered.configuration.repository}: "
                f"{render_parked_statuses(parked)}"
            )
    for registered, issues in snapshots:
        running = discover_issues(
            registered.configuration, RUNNING_LABEL, runner, issues=issues
        )
        if running:
            issue = running[0]
            action = (
                f"{registered.configuration.repository}#{issue.number}: "
                "reconcile running issue"
            )
            return "\n".join((*parked_rows, action))
        issue = discover_issue(
            registered.configuration,
            registered.configuration.trigger_label,
            runner,
            issues=issues,
            exclude=RUNNING_LABEL,
        )
        if issue is not None:
            action = (
                f"{registered.configuration.repository}#{issue.number}: "
                "oldest trusted ready issue"
            )
            return "\n".join((*parked_rows, action))
    return "\n".join(parked_rows) if parked_rows else "no eligible issue"


def build_status_report(
    config: OperatorConfiguration,
    runner: Runner = run_command,
    *,
    current_time: datetime | None = None,
) -> StatusReport:
    """Reconstruct visible GitHub state without writing local or remote state."""
    runner = cycle_runner(runner)
    rows: list[str] = []
    stale_parked_count = 0
    for registered in config.repositories:
        states: list[str] = []
        open_issues = discover_open_issues(registered.configuration, runner)
        known_issues = {issue.number: issue for issue in open_issues}
        parked = parked_issue_statuses(
            registered.configuration,
            runner,
            issues=open_issues,
            current_time=current_time,
        )
        stale_parked_count += sum(
            item.age_seconds > config.parked_age_days * 86400 for item in parked
        )
        for label in (
            registered.configuration.trigger_label,
            RUNNING_LABEL,
            *STATE_LABELS.values(),
        ):
            issues = discover_labeled_issues(
                registered.configuration, label, runner, issues=open_issues
            )
            states.append(
                f"{label}={','.join(str(issue.number) for issue in issues) or '-'}"
            )
        states.append(render_parked_statuses(parked))
        # Plan-stage states never opened a pull request.
        drafts = [
            str(issue.number)
            for issue in known_issues.values()
            if issue.labels & MANAGED_LABELS
            and not issue.labels & PULL_REQUEST_FREE_LABELS
            and linked_open_draft_pr(
                registered.configuration, issue.number, runner, retries=0
            )
            is not None
        ]
        states.append(f"linked-draft-pr={','.join(drafts) or '-'}")
        rows.append(f"{registered.configuration.repository}: " + " ".join(states))
    return StatusReport("\n".join(rows), stale_parked_count)


def config_flag(config_path: Path) -> str:
    return "" if config_path == default_config_path() else f" --config {config_path}"


def toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def init_repository(
    config_path: Path,
    repository: str,
    worker: str | None,
    allowed_authors: Sequence[str],
    runner: Runner = run_command,
) -> str:
    """Register one repository: clone, labels, then the config entry.

    The config entry comes last, so a failed clone or label call leaves the file
    untouched and the same command can run again. For a repository already in the
    file, the same command repairs the bare clone and the labels and leaves the
    file alone.
    """
    if REPOSITORY_PATTERN.fullmatch(repository) is None:
        raise RuntimeError(f"repository must look like OWNER/REPO, got {repository!r}")
    existing = config_path.exists()
    registered = None
    if existing:
        known = configuration_from_toml(config_path, runner).repositories
        registered = next(
            (r for r in known if r.configuration.repository.lower() == repository.lower()),
            None,
        )
    clone = default_repository_path(repository) if registered is None else registered.path
    actions: list[str] = []
    if clone.exists():
        bare = runner(("git", "-C", str(clone), "rev-parse", "--is-bare-repository"))
        if bare.returncode != 0 or bare.stdout.strip() != "true":
            raise RuntimeError(f"{clone} exists and is not a bare clone; move it away")
        actions.append(f"Bare clone already exists: {clone}")
    else:
        clone.parent.mkdir(parents=True, exist_ok=True)
        require_success(
            runner(("gh", "repo", "clone", repository, str(clone), "--no-upstream", "--", "--bare")),
            f"clone of {repository}",
        )
        actions.append(f"Cloned {repository} to {clone}")
    require_success(
        runner(("git", "-C", str(clone), "config", "remote.origin.fetch", TRACKING_REFSPEC)),
        "tracking refspec",
    )
    fetched = runner(("git", "-C", str(clone), "fetch", "--prune", "origin"))
    if fetched.returncode != 0:
        raise RuntimeError(
            f"git could not fetch {repository}: {fetched.stderr.strip()}. "
            "If git has no GitHub credentials, run: gh auth setup-git"
        )
    created = bootstrap_labels(
        Configuration(repository, frozenset(), READY_LABEL, ()), runner
    )
    actions.append(
        f"Created labels: {', '.join(created)}" if created else "All labels already exist"
    )
    if registered is not None:
        heading = f"{repository} is already in {config_path}; the file is unchanged."
        authors = ", ".join(sorted(registered.configuration.allowed_authors))
    else:
        block = ["[[repositories]]", f"repository = {toml_string(repository)}"]
        if worker is not None:
            block.append(f"worker = {toml_string(worker)}")
        if allowed_authors:
            block.append(
                "allowed_authors = [" + ", ".join(map(toml_string, allowed_authors)) + "]"
            )
        entry = "\n".join(block) + "\n"
        config_path.parent.mkdir(parents=True, exist_ok=True)
        if existing:
            text = config_path.read_text()
            config_path.write_text(text + ("" if text.endswith("\n") else "\n") + "\n" + entry)
        else:
            config_path.write_text(entry)
        heading = f"{'Updated' if existing else 'Created'} {config_path} for {repository}."
        authors = ", ".join(allowed_authors)
    operator = configuration_from_toml(config_path, runner)
    operator.runtime_directory.mkdir(parents=True, exist_ok=True)
    flag = config_flag(config_path)
    authors = authors or "your signed-in gh login"
    return (
        heading + "\n"
        + "\n".join(actions)
        + "\nNext:\n"
        f"  1. Add the label {READY_LABEL} to an issue opened by {authors}.\n"
        f"  2. patchcue doctor{flag}\n"
        f"  3. patchcue run-all{flag}"
    )


# Each CLI that can be signed out: argv0 -> (status argv, sign-in command).
CLI_SIGN_IN = {
    "codex": (("codex", "login", "status"), "codex login"),
    "claude": (("claude", "auth", "status"), "claude auth login"),
}
PUSH_PERMISSIONS = frozenset({"ADMIN", "MAINTAIN", "WRITE"})


def doctor(
    config: OperatorConfiguration,
    runner: Runner = run_command,
    *,
    config_path: Path | None = None,
) -> list[str]:
    """Return every failed check as one line that ends with the fix."""
    failures: list[str] = []
    flag = config_flag(config_path or default_config_path())
    checked_sign_in: set[str] = set()

    def check_cli(executable: str, missing: str) -> None:
        if shutil.which(executable) is None:
            failures.append(f"missing executable: {executable}. {missing}")
        elif executable in CLI_SIGN_IN and executable not in checked_sign_in:
            checked_sign_in.add(executable)
            status, sign_in = CLI_SIGN_IN[executable]
            if runner(status).returncode != 0:
                failures.append(f"{executable} is not signed in. Run: {sign_in}")

    have_gh = shutil.which("gh") is not None
    if not have_gh:
        failures.append(
            "missing executable: gh. Install the GitHub CLI from https://cli.github.com, "
            "then run: gh auth login"
        )
    for repo in config.repositories:
        name = repo.configuration.repository
        check_cli(
            repo.configuration.worker_command[0],
            f"It is the worker for {name}. Install it, or change `worker` or "
            "`worker_commands` in the config.",
        )
        reviewer = repo.configuration.reviewer_command
        default = (
            " The default reviewer is `claude`, even when the worker is `codex`."
            if reviewer == DEFAULT_REVIEWER_COMMAND
            else ""
        )
        check_cli(
            reviewer[0],
            f"It is the reviewer for {name}.{default} Install it, or change "
            "`reviewer_command` in the config.",
        )
    if not config.runtime_directory.is_dir() or not os.access(
        config.runtime_directory, os.W_OK
    ):
        failures.append(
            f"unusable runtime directory: {config.runtime_directory}. "
            f"Run: mkdir -p {config.runtime_directory}"
        )
    signed_in = False
    if have_gh:
        signed_in = runner(("gh", "auth", "status")).returncode == 0
        if not signed_in:
            failures.append("GitHub authentication failed. Run: gh auth login")
    for registered in config.repositories:
        repository = registered.configuration.repository
        bare = runner(
            ("git", "-C", str(registered.path), "rev-parse", "--is-bare-repository")
        )
        if bare.returncode != 0 or bare.stdout.strip() != "true":
            failures.append(
                f"registered path is not a bare clone: {registered.path}. Move any "
                f"directory there away, then run: patchcue init {repository}{flag}"
            )
        else:
            refspec = runner(
                ("git", "-C", str(registered.path), "config", "--get", "remote.origin.fetch")
            )
            if refspec.stdout.strip() != TRACKING_REFSPEC:
                failures.append(
                    f"bare clone lacks the origin tracking refspec: {registered.path}. "
                    f"Run: patchcue init {repository}{flag}"
                )
            elif runner(
                ("git", "-C", str(registered.path), "ls-remote", "--exit-code", "origin", "HEAD")
            ).returncode != 0:
                failures.append(
                    f"git cannot reach {repository} from {registered.path}. "
                    "Run: gh auth setup-git"
                )
        if not signed_in:
            continue
        result = runner(
            ("gh", "repo", "view", repository, "--json", "viewerPermission")
        )
        if result.returncode != 0:
            failures.append(
                f"GitHub repository access failed: {repository}. Check the name, "
                f"then run: gh repo view {repository}"
            )
            continue
        permission = read_json(result, "repository permission lookup")["viewerPermission"]
        if permission not in PUSH_PERMISSIONS:
            failures.append(
                f"gh login lacks push access to {repository} (permission: {permission}). "
                "Ask the repository owner for write access, or sign in as another user with: gh auth login"
            )
        present = repository_label_names(repository, runner)
        missing = [
            label
            for label in controller_labels(registered.configuration.trigger_label)
            if label not in present
        ]
        if missing:
            failures.append(
                f"missing labels on {repository}: {', '.join(missing)}. "
                f"Run: patchcue init {repository}{flag}"
            )
    return list(dict.fromkeys(failures))


def main(argv: Sequence[str] | None = None) -> int:
    supplied = tuple(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=f"patchcue {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    config_option = {
        "type": Path,
        "default": None,
        "help": "operator TOML (default: $XDG_CONFIG_HOME/patchcue/patchcue.toml)",
    }
    summaries = {
        "run-all": "poll once and run at most one worker",
        "dry-run": "show what run-all would pick up",
        "status": "show controller state from GitHub",
        "doctor": "check the setup and print the fix for each problem",
        "cleanup-runtime": "remove runtime files when idle",
    }
    for name, summary in summaries.items():
        command = commands.add_parser(name, help=summary)
        command.add_argument("--config", **config_option)
    command = commands.add_parser("init", help="register OWNER/REPO and create its clone and labels")
    command.add_argument("repository", metavar="OWNER/REPO")
    command.add_argument("--config", **config_option)
    command.add_argument("--worker", choices=sorted(DEFAULT_WORKER_COMMANDS))
    command.add_argument(
        "--allowed-author",
        action="append",
        default=[],
        metavar="LOGIN",
        help="GitHub login allowed to trigger runs (repeatable; default: your gh login)",
    )
    for name in ("resume-question", "override-rejection"):
        command = commands.add_parser(name, help="explicit operator action on one issue")
        command.add_argument("--config", **config_option)
        command.add_argument("--repository", required=True)
        command.add_argument("--issue", required=True, type=int)
        if name == "override-rejection":
            command.add_argument("--expected-head", required=True)
    args = parser.parse_args(supplied)
    if args.command == "init":
        try:
            print(
                init_repository(
                    args.config or default_config_path(),
                    args.repository,
                    args.worker,
                    args.allowed_author,
                )
            )
        except RuntimeError as error:
            print(f"patchcue init: {error}", file=sys.stderr)
            return 1
        return 0
    try:
        config = configuration_from_toml(args.config or default_config_path())
    except RuntimeError as error:
        print(f"patchcue: {error}", file=sys.stderr)
        return 1
    if args.command == "resume-question":
        return operator_resume_question(config, args.repository, args.issue)
    if args.command == "override-rejection":
        return operator_override_rejection(
            config, args.repository, args.issue, args.expected_head
        )
    if args.command == "run-all":
        return run_all(config)
    if args.command == "cleanup-runtime":
        print(f"removed {cleanup_runtime(config)} runtime entries")
        return 0
    if args.command == "dry-run":
        print(dry_run(config))
        return 0
    if args.command == "status":
        report = build_status_report(config)
        print(f"runtime={runtime_status(config)}\n{report.text}")
        return int(report.stale_parked_count > 0)
    failures = doctor(config, config_path=args.config)
    print("healthy" if not failures else "\n".join(failures))
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
