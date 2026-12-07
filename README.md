# PatchCue

[![test](https://github.com/fbserg/patchcue-oss/actions/workflows/test.yml/badge.svg)](https://github.com/fbserg/patchcue-oss/actions/workflows/test.yml)

PatchCue hands a GitHub issue to Codex or Claude Code on your own machine. Label an issue `patchcue:ready` and the agent posts a plan, works in a fresh git worktree, and opens a draft PR. A second model reviews the plan and the diff. You merge.

Only GitHub logins you list can start a run. A plan that touches something risky waits until a listed login adds `patchcue:go`. PatchCue is one Python file with no dependencies, no server, no API key and no database. It drives the `gh`, `codex` and `claude` CLIs that are already signed in on the machine. State lives in issue labels and one log comment on each issue. PatchCue never merges unless you configure a land command.

Hosted agents run on someone else's infrastructure and bill separately. PatchCue runs on the logins you already pay for, on your machine, and ends at a draft PR for a human to merge.

<!-- demo: link a real issue and its draft PR here -->

## Quickstart

Requirements: Python 3.12 or newer, git, and signed-in `gh`, `codex` and `claude` CLIs. Run `gh auth setup-git` once so that plain `git` can fetch and push with your `gh` login. The default worker is `codex` and the default reviewer is `claude`, so both CLIs are needed unless you change one.

```sh
pipx install git+https://github.com/fbserg/patchcue-oss
patchcue init OWNER/REPO --allowed-author YOUR-LOGIN
patchcue doctor
```

`uvx --from git+https://github.com/fbserg/patchcue-oss patchcue --help` runs it without installing. Inside a checkout, `python3 patchcue.py` works the same way.

`init` makes a bare clone under `~/.local/state/patchcue/repos/`, creates the PatchCue labels on the repository, and writes `~/.config/patchcue/patchcue.toml`. Run it again if it stops halfway. `doctor` prints one line with the fix for each problem it finds, or `healthy`.

Open an issue as a listed login and add the label `patchcue:ready`. Then run one pass:

```sh
patchcue dry-run   # shows what the next run would pick up
patchcue run-all
```

PatchCue claims the issue, starts the worker, and returns when the worker finishes. The plan appears as an issue comment. If the plan is not gated, the worker continues straight to a draft PR, the reviewer posts a verdict on the PR, and the issue is done.

If the plan is gated, the issue gets `patchcue:awaiting-go` and the worker stops. Read the plan. When you agree, add the label `patchcue:go` and run `patchcue run-all` again. The reviewer checks the plan once, then the worker resumes and opens the draft PR. The next `run-all` has nothing left to do for that issue.

- The trigger is the author of the issue. Any `allowed_authors` login that opened the issue counts, whoever adds the label.
- PatchCue rejects `patchcue:go` from the login that `gh` is signed in as on the machine, because that account is also the agent's. To approve plans, list a second login in `allowed_authors` and apply `patchcue:go` from it. Or sign `gh` in as a separate account and list your own login.

## How an issue moves

| Label | Meaning | What moves it on |
| --- | --- | --- |
| `patchcue:ready` | Eligible. Removed at claim. | You add it. |
| `patchcue:running` | A worker is active. | The worker finishes or the controller restarts it once after a crash. |
| `patchcue:awaiting-go` | A gated plan is parked. | A listed login adds `patchcue:go`. |
| `patchcue:question` | The worker needs a fact. | Answer on the issue, then `patchcue resume-question`. |
| none | A draft PR passed review. Recorded as `delivered`. | You merge. |
| `patchcue:landed` | The land command merged the PR. | Nothing. |
| `patchcue:rejected` | The second review rejection. | `patchcue:go` from a listed login, or `override-rejection`. |
| `patchcue:blocked` | A failure, with the reason in the log comment. | Remove the label and add `patchcue:ready` again. |
| none | The worker found a duplicate or finished work. Recorded as `superseded`. | Nothing. |

A run ends in a draft PR, a question, or `superseded`. The log comment starts with `<!-- patchcue:run v=2 issue=N -->` and records the attempt, state, base revision and result. `run-all` exits 0 once the outcome is recorded on the issue, a `blocked` one included, and exits non-zero only when the controller itself fails.

## Trust model

- Only issues opened by a login in `allowed_authors` are picked up. The default is the login `gh` is signed in as.
- Only a listed login can approve a gated plan with `patchcue:go`. PatchCue reads the issue timeline for who applied the label and ignores anyone else.
- Issue titles, bodies and comments reach the agent as a JSON snapshot file and as untrusted evidence for the reviewer. They never enter a command line.
- The agent runs with the rights you give its CLI, on your machine, inside a fresh worktree of the default branch. The worktree limits where it starts, not what it can reach.
- The example worker for `codex` runs `codex exec --approve-for-me` with network access on inside the workspace-write sandbox. The example worker for `claude` runs `claude -p --model opus --effort high --dangerously-skip-permissions`, which skips every permission prompt. Replace either with `worker_commands` in the config.
- The reviewer runs with no tools and sees the issue, the plan, the PR body and the diff.
- The agent posts its plan and outcome with the same GitHub account the controller uses. PatchCue trusts comments from that account, so a compromised agent can forge them, and it can use any other right that account has on GitHub. PatchCue does not protect against this. Use an account that can push only to the repositories you register.
- The controller rejects `patchcue:go` from its own login.

## Review

Before a gated plan resumes, the reviewer reads the plan once. After a draft PR opens, the reviewer reads the PR body and diff. The default reviewer is `claude -p --model sonnet`. Each review is a comment with `VERDICT: proceed` or `VERDICT: reject`, a rubric version and findings. A rejection counts only when it cites a rubric rule. Otherwise it becomes `proceed`. Passing plan and diff reviews omit nits and publish no findings.

The first cited rejection of a plan or diff sends the worker back once, with the review as its instructions. The second parks the issue as `patchcue:rejected`.

To override a rejected review, a listed login adds `patchcue:go` to the issue. Or run `patchcue override-rejection --repository OWNER/REPO --issue N --expected-head X`. X is the 40-character PR head SHA for a diff review, or the id of the rejected plan comment for a plan review. An overridden diff review records `delivered`. An overridden plan review resumes the worker once without another plan review.

By default every diff is reviewed. When you set `gate_surfaces`, the reviewer runs only on diffs that touch a matching file, and other diffs get a `RUBRIC: skipped` proceed comment.

## Configuration

`patchcue init` writes this and nothing more is required:

```toml
[[repositories]]
repository = "OWNER/REPO"
```

Optional keys on each `[[repositories]]` entry:

| Key | Default | Use |
| --- | --- | --- |
| `path` | `~/.local/state/patchcue/repos/OWNER-REPO.git` | The bare clone. Never point it at a working checkout. |
| `allowed_authors` | the signed-in `gh` login | Logins that can start runs and approve plans. |
| `trigger_label` | `patchcue:ready` | The label that starts a run. |
| `worker` | the `[operator]` worker | Which `worker_commands` entry to use. |
| `gate_surfaces` | `[]` | Globs. A plan whose `EVIDENCE` names a matching path is gated, and only matching diffs get a diff review. |
| `auto_approve_gates` | `false` | Resume gated plans without `patchcue:go`. The plan review still runs. |
| `reviewer_command` | the `[operator]` reviewer | Reviewer argv. PatchCue appends `--allowedTools ""` for `claude` reviewers. |
| `review_timeout_seconds` | `600` | Reviewer time limit. |
| `polling_order` | position in the file | Lower values are polled first. Must be unique. |
| `land_command` | none | Argv run after a proceed review as `<argv...> <issue> <pr> <head sha>` in a fresh worktree. Exit 0 records `landed`. It must return 0 when the PR is already merged. |
| `land_timeout_seconds` | `5400` | Land command time limit. |
| `start_command` | none | Argv run before each worker start with the repository and issue appended. A failure blocks the run. |

Optional machine-wide keys under `[operator]`:

| Key | Default | Use |
| --- | --- | --- |
| `runtime_directory` | `~/.local/state/patchcue/runtime` | Lock files. |
| `timeout_seconds` | `3600` | Worker time limit. One retry follows the first timeout. |
| `review_timeout_seconds` | `600` | Default reviewer time limit. |
| `parked_age_days` | `3` | `status` exits 1 when a parked issue is older. |
| `worker` | `codex` | `codex` or `claude`, or a name you add. |
| `worker_commands.NAME` | see Trust model | Argv for a worker. PatchCue appends the prompt as the last argument. |
| `reviewer_command` | `["claude", "-p", "--model", "sonnet"]` | Reviewer argv. |

`config/patchcue.example.toml` lists every key. `XDG_CONFIG_HOME` and `XDG_STATE_HOME` move the default locations.

## Scheduling

PatchCue polls once per invocation, so schedule `run-all`. One run at a time is a hard limit: a second invocation while one is active exits without working.

Cron, every five minutes:

```cron
*/5 * * * * /home/you/.local/bin/patchcue run-all >> /home/you/.local/state/patchcue/cron.log 2>&1
```

A systemd user timer, in `~/.config/systemd/user/`:

```ini
# patchcue.service
[Service]
Type=oneshot
ExecStart=%h/.local/bin/patchcue run-all

# patchcue.timer
[Timer]
OnCalendar=*:0/5
Persistent=true
[Install]
WantedBy=timers.target
```

```sh
systemctl --user enable --now patchcue.timer
```

The scheduled job needs the same `gh`, `codex` and `claude` sign-ins as your shell. A user service started at boot may need `loginctl enable-linger`.

## Commands

| Command | Use |
| --- | --- |
| `patchcue init OWNER/REPO [--worker codex\|claude] [--allowed-author LOGIN]` | Register a repository. |
| `patchcue doctor` | Check sign-ins, clones, labels and write access. |
| `patchcue dry-run` | Show what `run-all` would pick up. |
| `patchcue run-all` | Poll once and run at most one worker. |
| `patchcue status` | Show every parked and running issue, and whether a run is active. |
| `patchcue resume-question --repository OWNER/REPO --issue N` | Resume a `patchcue:question` issue after you answered. |
| `patchcue override-rejection --repository OWNER/REPO --issue N --expected-head X` | Accept a rejected review. |
| `patchcue cleanup-runtime` | Remove lock files when `status` shows `runtime=idle`. |

Every command except `init` takes `--config PATH`. `docs/operations.md` covers recovery. `docs/protocol.md` lists every marker and field the worker may write.

## Where state lives

- Issue labels hold the state.
- One comment per issue, marked `patchcue:run`, holds the attempt, base revision, review counts and result.
- Plan, outcome and review comments are ordinary comments on the issue and the PR.
- Branches, commits and the draft PR hold the work.
- The bare clones and run worktrees live under `~/.local/state/patchcue/`. Lock files live in the runtime directory. Neither holds anything that GitHub does not.

PatchCue works with GitHub repositories only and runs one worker at a time across all registered repositories.

## License

MIT.
