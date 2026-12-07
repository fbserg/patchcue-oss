# Worker protocol reference

This file lists every marker, field and value that the controller reads from
worker comments, and every label and worklog field the controller writes. It is
taken from `patchcue.py`. Where this file and the code differ, the code wins.

## 1. Trust

- The controller login is the account that `gh api user` returns for the `gh`
  session the controller uses. The worker must post comments through the same
  session. A comment from any other login is ignored by every parser below.
- A marker only counts when it is exactly the first line of the comment body.
- Issue titles, bodies and other people's comments are untrusted data. Only
  logins in the repository's `allowed_authors` start runs or approve gates.

## 2. How the worker is started

- Before each invocation, if the repository sets `start_command`, the controller
  runs it with the repository and the issue number as two final arguments. A
  nonzero exit or a timeout blocks the issue before the worker starts.
- argv: the configured `worker_commands` entry, then one final element, the
  prompt. The prompt is `prompts/resolve-issue.md` with two placeholders replaced
  and nothing else substituted: `{{REPOSITORY}}` (`owner/name`) and
  `{{ISSUE_NUMBER}}` (decimal).
- After the template, the controller appends in this order, only when it
  applies:
  1. On a recovery or resume invocation: `This is a recovery invocation. Resume
     from the saved plan, branch and issue comments for this repository and
     issue; do not start the work over.`
  2. On a rework invocation: the diff rework or plan rework instruction in
     section 9.
- Last, the controller adds the line `Issue snapshot: <absolute path>`. The
  snapshot is JSON from `gh issue view N --json
  number,title,body,comments,labels,assignees,author,state,url`, taken just
  before the run. The file is deleted after the invocation.
- cwd: a fresh detached git worktree of the remote default branch, fetched just
  before the run. The same path is reused for every run of a repository. The
  worktree is removed after the run. If git refuses (uncommitted or untracked
  files), it stays and the next run moves it aside to `<path>-kept-<UTC time>`.
- Time limit: `[operator].timeout_seconds` (positive integer, default 3600). On
  timeout the controller records exit status 124 and the text `Worker command
  exceeded configured timeout of N seconds.`
- Exit status: `0` means the worker finished its turn. Any other status with no
  outcome comment blocks the issue.
- The worker never merges. The controller verifies the pull request and, if the
  repository sets `land_command`, may merge after review.

## 3. Comment markers read from the worker

| Marker (first line, exact) | Meaning |
| --- | --- |
| `<!-- patchcue:plan v=1 issue=N -->` | The plan comment for issue N |
| `<!-- patchcue:outcome v=1 issue=N -->` | The outcome comment for issue N |

Rules:

- Only issue comments by the controller login are scanned, in GitHub order.
- The last plan comment wins. A later plan comment discards any earlier outcome:
  the outcome must come after the plan it belongs to.
- The last outcome comment wins.
- Comment ids matter on a question resume (section 7). A plan whose id is at or
  below `Question resume after comment` is treated as the old plan, and an
  outcome whose id is at or below it is ignored.
- Editing a plan comment changes its `updated_at`, which matters at the gate
  (section 6).

## 4. Field syntax

A field is a line that starts at column 0 with `KEY:` where KEY is the exact
name, with the value on the same line. The first matching line in the comment
wins. The value is the rest of the
line with leading and trailing spaces, tabs and carriage returns removed. A
field with an empty value counts as present with an empty string, and for the
presence checks marked "nonblank" below it counts as missing.

Enum fields (`GATE`) use the text before the first spaced dash. The separators
are space, one of `-`, `–` or `—`, then space. `GATE: required — drops
a column` reads as `required`. The annotation is never parsed. `PROTOCOL` and
`OUTCOME` do not strip a suffix and must match exactly.

## 5. Plan comment

First line `<!-- patchcue:plan v=1 issue=N -->`. Fields the controller reads:

| Field | Allowed values | Effect |
| --- | --- | --- |
| `PROTOCOL` | `v1` exactly | Any other value or missing: state `blocked`, `Worker plan has an unknown PROTOCOL.` |
| `GATE` | `required` or `none` | Any other value or missing: `blocked`, `Worker plan has an invalid GATE.` |
| `EVIDENCE:` | block | A line that is exactly `EVIDENCE:` (trailing spaces allowed) opens a block that runs until the next line starting with `[A-Z][A-Z_]*:` or the end of the comment. Path-like tokens inside it are matched against the repository's `gate_surfaces` globs (`fnmatch`, case sensitive). A match gates the plan. |
| `QUESTION` | nonblank text | The plan pauses for an answer (section 7). |

Other fields in the plan, such as `ACCEPTANCE:`, are not parsed. The whole plan
text goes to the plan reviewer and to the diff reviewer as evidence.

A plan is gated when `GATE` is `required` or an `EVIDENCE` token matches a
`gate_surfaces` glob. A plan with `GATE: none` and no `gate_surfaces` match is
not gated.

The controller does not enforce the gate against an outcome. A worker that
posts an outcome comment has already passed the gate as far as the controller
is concerned. A gated worker must therefore stop after the plan and post no
outcome until the controller resumes it.

## 6. Outcome comment

First line `<!-- patchcue:outcome v=1 issue=N -->`. Fields:

| `OUTCOME` value | Required fields | Resulting state |
| --- | --- | --- |
| `pr` | `PR: #N` or `PR: N` (decimal digits only) | `awaiting-review` once the pull request is verified (below) |
| `superseded` | none | `superseded` |
| `question` | `QUESTION` nonblank | `question` |

- Missing `OUTCOME` or any other value: `blocked`, `Worker posted an unknown
  OUTCOME.`
- `question` without a nonblank `QUESTION`: `blocked`, `Question outcome requires
  QUESTION.`
- `pr` with a missing or malformed `PR`: `blocked`, `Worker PR outcome has no
  valid pull request number.`

### Pull request verification for `OUTCOME: pr`

The controller runs `gh issue view N --json closedByPullRequestsReferences` and
picks the reference whose number equals `PR` and whose URL equals
`https://github.com/<repository>/pull/<PR>` (case-insensitive). It then runs
`gh pr view <PR> --json number,state,isDraft,url,headRefOid,body,mergedAt`. The
pull request passes when it is `OPEN` and a draft. A merged pull request fails
here. The review stage (section 10) accepts a pull request that merged later,
because `land_command` may have merged it before the controller recorded `landed`.

- The pull request body must contain a closing keyword for the issue, such as
  `Fixes #N`. GitHub then lists it in `closedByPullRequestsReferences`. `Refs #N`
  does not.
- The lookup retries up to three times, sleeping 15, 30 and 45 seconds, to wait
  for GitHub to index the reference.
- Not found, not a draft, or not open: `blocked`, `Worker PR outcome
  has no linked open draft pull request.`
- On success the worklog `Verified artifact` is the pull request URL and the
  `Result` is `Verified open draft PR: <url>`.

## 7. What the controller decides after each worker run

Order of checks after the worker exits, first match wins:

1. No outcome and the worker timed out: state `incomplete` (see below).
2. The plan being read is the old plan from before a question resume and there
   is no new outcome: `blocked`, `Question resume produced no new plan or
   outcome.`
3. No trusted plan comment: `blocked`, `Worker posted no trusted protocol plan.`
4. `PROTOCOL` is not `v1`: `blocked`. `GATE` is invalid: `blocked`.
5. The plan has a nonblank `QUESTION` and is not the old plan: `question`.
   A plan `QUESTION` wins over any outcome.
6. No outcome:
   - exit status not 0: `blocked`, `Worker exited with status N and posted no
     outcome.`
   - plan is gated: `awaiting-go`, `Worker plan requires an authorized go
     decision.`
   - otherwise `incomplete`, `Worker exited successfully without a protocol
     outcome.`
7. Outcome present: parse by `OUTCOME` (section 6). The exit status is not
   consulted.

`incomplete` is then normalised:

- Not a timeout, or this is attempt 2 or later: `blocked`. A clean exit with no
  outcome is never retried.
- A timeout on attempt 1: the worklog is saved as `incomplete`, the issue keeps
  `patchcue:running`, and the next poll starts attempt 2 as a recovery
  invocation. A second timeout blocks.
- State `awaiting-go` produced by a run that was resumed after a gate approval
  (`Authorization` begins `Gate approved by `) becomes `blocked`: `Authorized
  gate resume exited without a protocol outcome.`

`run-all` exits 0 whenever every outcome is recorded on GitHub, `blocked` included,
so a scheduled job does not look failed. It exits non-zero only when the
controller itself fails. `resume-question` and `override-rejection` exit 1 when
their issue ends `blocked`.

## 8. Gate

- A gated plan with no outcome parks as `awaiting-go` (label
  `patchcue:awaiting-go`). The worker has stopped. No branch or outcome should
  exist yet.
- A human in `allowed_authors` applies `patchcue:go`. The controller reads the
  issue timeline for the last `labeled` or `unlabeled` event of that label. It
  rejects the approval, removes the label and keeps the issue parked when:
  - there is no matching timeline event,
  - the actor is the controller login,
  - the actor is not in `allowed_authors`,
  - the event is older than the worklog's `Invocation finished`,
  - the plan comment was edited after the approval time.
- With `auto_approve_gates = true` the actor is `repository-policy` and no label
  is needed. The plan-edit check is skipped.
- Before the worker is resumed, the plan reviewer reads the plan (section 10).
  On `proceed` the controller records `Authorization: Gate approved by <actor>
  at <time> for plan comment <id>`, removes `patchcue:go`, sets
  `patchcue:running` and starts the worker with the recovery paragraph.
- The approval is bound to that plan comment id. Before any later resume that
  relies on it (crash recovery, diff rework, second attempt), the controller
  checks that the last trusted plan comment still has that id and was not edited
  after the approval. If not, the issue returns to `awaiting-go` with
  `Authorization: none` and `patchcue:go` is removed. This does not apply under
  `auto_approve_gates`. A worker that posts a replacement plan after approval
  therefore needs a new `patchcue:go`.
- A resumed worker must post an outcome. Stopping at the gate again after an
  approval blocks the issue (section 7).

## 9. Question resume and rework

### Question resume

- `question` is not resumed by a label. The operator runs
  `resume-question --config PATH --repository R --issue N`. The issue must be
  open and authored by an `allowed_authors` login, the controller login must be
  in `allowed_authors`, and no other controller run may be active.
- The controller sets `Question resume after comment` to the id of the last
  trusted outcome comment, or of the last plan comment if there is no outcome,
  records `Authorization: Question resume authorized by <actor> at <time>`,
  and starts the worker with the recovery paragraph.
- The resumed worker should post a new plan, a new outcome, or both, after
  reading the answer in the issue thread. Anything with an id at or below the
  stored id is ignored for the outcome and treated as the old plan.
- A new plan comment with a nonblank `QUESTION` parks again. A new outcome is
  parsed normally and the old plan's `QUESTION` is ignored. Posting nothing new
  blocks.

### Diff rework

After the first cited diff rejection the controller starts the worker once more
with this paragraph appended (`N`, `SHA` filled in):

> PatchCue's diff review rejected pull request #N at head SHA. Read the review
> comment on that pull request whose first line is `<!-- patchcue:review v=1
> sha=SHA -->`. Address every cited RULE finding, push the fix to the same
> branch, and post a new marked outcome. This is the single rework PatchCue
> grants; a second rejection parks the issue.

### Plan rework

After the first cited plan rejection:

> PatchCue's plan review rejected the marked plan in issue #N comment ID. Read
> the review comment on the issue whose first line is `<!-- patchcue:plan-review
> v=1 id=ID -->`. Address every cited RULE finding and post a revised marked
> plan. Then stop at the gate exactly as the original plan did: no branch, no
> outcome. This is the single rework PatchCue grants; a second rejection parks
> the issue.

The rework count is the worklog `Review reject` field. It allows one rework per
issue across plan and diff reviews. A diff rejection of an already merged pull
request grants no rework and parks the issue as `rejected`.

### Rejection override

An issue in state `rejected` leaves it in one of two ways. Both need an
`allowed_authors` login and the same checks as the gate (section 8).

- A human applies `patchcue:go`. The controller treats it as an override of the
  recorded rejection.
- The operator runs `override-rejection --config PATH --repository R --issue N
  --expected-head X`. `X` is the pull request head sha for a diff rejection, or
  the rejected plan comment id for a plan rejection. It must match the recorded
  rejection, and for a diff the pull request must still be an open draft at that
  head with a rejecting review comment. The issue must be open and authored by an
  `allowed_authors` login, and the controller login must be in `allowed_authors`.

A diff override posts the override receipt (section 10) on the pull request and
sets the state `delivered`. A plan override records `Authorization: Plan review
rejection overridden by <actor> at <time>` and starts the worker with the
recovery paragraph.

## 10. Comments the controller writes

### Worklog comment

First line `<!-- patchcue:run v=2 issue=N -->`, second line `## PatchCue run`, a
blank line, then one `- Label: value` line per field in section 12. One per
issue, edited in place. A second worklog comment, a repeated field label, a
malformed value, or a forged authority record blocks the issue with a plain
comment: `PatchCue cannot read this issue's worklog and will not work it: <error>.
The worklog comment is unchanged. Repair or delete it, then remove
patchcue:blocked.`

### Diff review comment, on the pull request

```
<!-- patchcue:review v=1 sha=<40 hex head sha> -->
VERDICT: proceed|reject
MODEL: <model name, or none>
RUBRIC: v3
FINDINGS:
<blocking findings on reject, "- None." on proceed>
```

One per head sha. When no changed file matches `gate_surfaces` (and the list is
not empty) the controller posts the same comment with `MODEL: none`, `RUBRIC:
skipped`, `VERDICT: proceed` and one `NOTE` finding, and runs no reviewer. An
empty `gate_surfaces` list reviews every diff.

### Plan review comment, on the issue

```
<!-- patchcue:plan-review v=1 id=<plan comment id> -->
VERDICT: proceed|reject
MODEL: <model name>
RUBRIC: plan-v3
FINDINGS:
<blocking findings on reject, "- None." on proceed>
```

One per plan comment id. If the plan comment was edited after its review, the
issue blocks.

### Override receipt, on the pull request

```
<!-- patchcue:override v=1 sha=<head sha> -->
DISPOSITION: operator-override
ACTOR: <login>
AUTHORIZED_AT: <timestamp>
REJECTED_REVIEW: patchcue:review v=1 sha=<head sha>
```

### What the reviewer must return

The reviewer runs with no tools and receives the rubric file plus evidence on
stdin. The controller reads its stdout:

- Exactly one line matching `^VERDICT:\s*(proceed|reject)\s*$`. Zero or two
  or more block the issue.
- Lines starting with `VERDICT:`, `MODEL:`, `RUBRIC:` or `FINDINGS:` are
  dropped and the rest becomes the findings text.
- A `reject` whose findings contain no rule citation is changed to `proceed`
  with a `NOTE` line. A citation is `rule 1` to `rule 3` (also `rule: 2`,
  `rule #3`, case-insensitive), or a bullet line beginning `- [1]`, `* 2.`,
  `- 3)` or `- 1:` with a digit from 1 to 3.

Evidence sent to the diff reviewer, in order: `prompts/diff-review.md`, the
issue title and body, the last trusted plan comment, the pull request body and
the pull request diff. The plan reviewer gets `prompts/plan-review.md` and the
last trusted plan comment. Each evidence block is labelled untrusted.

## 11. Labels the controller writes

Missing labels are created at the start of every poll with the colour and
description shown. `trigger_label` defaults to `patchcue:ready`.

| Label | Colour | Description | Applied when | Removed when |
| --- | --- | --- | --- | --- |
| `<trigger_label>` | `1f883d` | Eligible for PatchCue | Set by a human. | The controller claims the issue (after adding `patchcue:running`). |
| `patchcue:running` | `fbca04` | PatchCue worker is active | State is `running` or `incomplete`. | The state moves on. |
| `patchcue:blocked` | `d73a4a` | PatchCue needs recovery | State `blocked`. | A human removes it. Applying the trigger label again then retries on the same worklog. |
| `patchcue:question` | `d876e3` | PatchCue needs an answer | State `question`. | The state moves on. |
| `patchcue:awaiting-go` | `f9d0c4` | PatchCue awaits authorized approval | State `awaiting-go`. | The state moves on. |
| `patchcue:go` | `2da44e` | Authorized human approval for PatchCue | Set by a human, never by the controller. | The controller removes it when it acts on it or rejects it. |
| `patchcue:rejected` | `b60205` | PatchCue review rejected the change | State `rejected`. | The state moves on. |
| `patchcue:landed` | `2da44e` | PatchCue landed the fix | State `landed`. | The state moves on. |

States `awaiting-review`, `delivered` and `superseded` carry no
label. The controller keeps the managed labels equal to the one the worklog
state implies, and adds or removes only the labels in this table. Claim order:
create the worklog, add `patchcue:running`, remove the trigger label.

## 12. Worklog fields

Format `- <Label>: <value>`, one per line, in this order. A value that contains
line breaks is written with the breaks turned into spaces. When reading, the
first line for each label wins, a repeated label is an error, and the authority
fields (`Authorization`, `Rejection`, `Context`) are read only from lines above
`Result`.

| Label | Type and allowed values | Required on read | Written as |
| --- | --- | --- | --- |
| `Attempt` | integer | yes | `1` at claim. Plus one on a gate resume, a question resume, a rework or a retry after blocked. `2` on a crash recovery or timeout retry. |
| `State` | text | yes | One of `running`, `incomplete`, `awaiting-review`, `blocked`, `question`, `awaiting-go`, `rejected`, `superseded`, `delivered`, `landed`. |
| `Authorization` | `none`, or one of the three records below | no, default `none` | See below. |
| `Rejection` | `none`, or one of the two records below | no, default `none` | See below. |
| `Context` | `none`, or one of the records below | no, default `none` | See below. |
| `Base revision` | `pending`, or a 40 character commit sha | yes | The default branch head the run worktree was created at. |
| `Invocation started` | ISO 8601 UTC time, for example `2026-01-01T00:00:00+00:00` | yes | When the attempt began. |
| `Invocation finished` | ISO 8601 UTC time, or `pending` | yes | `pending` while a worker may run. |
| `Last process outcome` | text | yes | `invocation pending`, `question resume pending`, `Worker exited successfully.`, `Worker exited with status N.`, the timeout text, or the result of the last parse. |
| `Verified artifact` | `none`, or a pull request URL | yes | The verified pull request. |
| `Review proceed` | integer | no, default 0 | Count of proceed verdicts. |
| `Review reject` | integer | no, default 0 | Count of cited reject verdicts acted on. The first starts the single rework, the second parks the issue. |
| `Result` | text | yes | The parsed detail text. |
| `Question resume after comment` | integer comment id | no, default 0 | Omitted from the comment while 0. |

Values for the authority fields. Anything else in these fields makes the
worklog unreadable and blocks the issue.

- `Authorization`:
  - `Gate approved by <actor> at <time> for plan comment <id>`
  - `Question resume authorized by <actor> at <time>`
  - `Plan review rejection overridden by <actor> at <time>`
- `Rejection`:
  - `Review rejected pull request #<N> at <40 hex head sha>.`
  - `Plan review rejected the plan for issue #<N> in comment <id>.`
- `Context`:
  - `Retry after blocked: <last process outcome>`
  - `Worker command exceeded configured timeout of <N> seconds.` and several of
    these joined by `; `.

`<actor>` is a GitHub login, or `repository-policy` under `auto_approve_gates`.
`<time>` is the GitHub timestamp of the label event, or the time of the operator
action. Neither contains a space.

## 13. States

| State | Reached when | Label | `run-all` exit |
| --- | --- | --- | --- |
| `running` | Claimed, resumed, or a worker is in flight. | `patchcue:running` | |
| `incomplete` | Timeout on attempt 1 with no outcome. | `patchcue:running` | 0 |
| `awaiting-go` | Gated plan, no outcome, exit 0. | `patchcue:awaiting-go` | 0 |
| `question` | `QUESTION` in the plan, or `OUTCOME: question`. | `patchcue:question` | 0 |
| `awaiting-review` | `OUTCOME: pr` verified. The diff review runs in the same poll. | none | |
| `delivered` | Diff review `proceed`, no `land_command`, or an override of a rejected diff review. | none | 0 |
| `landed` | Diff review `proceed` and `land_command` exited 0. | `patchcue:landed` | 0 |
| `rejected` | A second cited rejection of a plan or diff, or a cited diff rejection of a merged pull request. | `patchcue:rejected` | 0 |
| `superseded` | `OUTCOME: superseded`. | none | 0 |
| `blocked` | Any failure above, a failed or timed-out `land_command`, a reviewer that fails, times out or returns no single verdict, or an unreadable worklog. | `patchcue:blocked` | 0 |

`delivered`, `landed`, `superseded` and `blocked` are terminal.
`awaiting-go`, `question` and `rejected` are parked and
wait for a human. A parked or terminal issue is not worked again until its human
action happens, except that a blocked issue is retried when a human removes
`patchcue:blocked` and applies the trigger label.

The `land_command` is called as `<argv...> <issue number> <pull request number>
<head sha>`, in a fresh run worktree. Exit 0 records `landed` with
`Landed: <last nonblank stdout line>`. Any other exit status, or a timeout,
records `blocked` with the status and the last 20 lines of stdout and stderr.
