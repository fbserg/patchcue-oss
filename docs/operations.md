# Operations

## Scheduling

`patchcue run-all` polls once and runs at most one worker across all registered repositories. If another run is active, it exits 0 without working. Schedule it with cron or a systemd user timer. The README has an example of each.

The scheduled job needs the same `gh`, `codex` and `claude` sign-ins as your shell. Run `patchcue doctor` from the scheduler's environment to check them.

## Registered clones

Each repository entry points at a bare clone that PatchCue fetches before every worker run. `patchcue init OWNER/REPO` creates it under `~/.local/state/patchcue/repos/`. Never register a working checkout.

To create a clone by hand:

```sh
gh repo clone OWNER/REPO /path/to/clone --no-upstream -- --bare
git -C /path/to/clone config remote.origin.fetch '+refs/heads/*:refs/remotes/origin/*'
git -C /path/to/clone fetch --prune origin
```

Run worktrees appear in a `patchcue-runs/` directory beside the clone. Every run worktree shares the clone's git config, so copy settings the worker needs, such as `core.hooksPath`, into the clone. PatchCue removes a run worktree after each run. If git refuses because the worktree holds uncommitted files, the worktree stays and the next run moves it aside as `<path>-kept-<UTC time>`. Nothing is deleted.

## Operator commands

| Command | When to use it |
| --- | --- |
| `status` | First check after any interruption. It lists issues by state, marks parked issues with their age, and prints `runtime=active` or `runtime=idle`. It exits 1 when a parked issue is older than `parked_age_days`. |
| `dry-run` | Before the first scheduled run, and when an issue is not picked up. It shows what the next `run-all` would work on and changes nothing. |
| `resume-question` | An issue carries `patchcue:question` and you answered it in the issue thread. |
| `override-rejection` | A review rejected a plan or diff twice and you accept the work anyway. |
| `cleanup-runtime` | After a crash, when `status` shows `runtime=idle`. It removes leftover runtime files and never the lock. |

`resume-question` records who ran it and resumes the worker with the new facts. The issue must be open and opened by a login in `allowed_authors`.

```sh
patchcue resume-question --repository OWNER/REPO --issue N
```

`override-rejection` takes `--expected-head`. For a rejected diff, pass the current 40-character head SHA of the draft PR. PatchCue requires a rejected review at that head, posts a `patchcue:override` receipt on the PR, and records `delivered`. For a rejected plan, pass the id of the rejected plan comment. That comment id is in the `patchcue:plan-review` comment on the issue. PatchCue resumes the worker once without another plan review. A new head or a later rejection does not inherit the override.

```sh
patchcue override-rejection --repository OWNER/REPO --issue N --expected-head HEAD-SHA-OR-PLAN-COMMENT-ID
```

A listed login can also add `patchcue:go` to a rejected issue, with the same effect.

## Recovery after a crash

1. Run `patchcue status`. If it shows `runtime=active`, a controller or worker is still running. Wait.
2. If an issue carries `patchcue:running` and the runtime is idle, run `patchcue run-all`. PatchCue first looks for a linked draft PR, then resumes the worker once. A second failed attempt records `patchcue:blocked` in the issue's log comment.
3. Keep the branch and commits for inspection. Do not delete the log comment to force another run.
4. Run `patchcue cleanup-runtime --config PATH` if leftover runtime files bother you. It refuses while a run is active. Never manually delete runtime or lock files while a worker may still run.

A blocked issue retries after you remove `patchcue:blocked` and add `patchcue:ready` again. The retry continues on the same log comment.

A GitHub read that fails with HTTP 404, 502, 503 or 504 is retried once after one second. A second failure stops the controller with the endpoint named. A failed read never counts as an empty log.

## Disable and uninstall

1. Stop and disable the timer or remove the cron line.
2. Run `patchcue status` and wait until no issue is running.
3. Run `patchcue cleanup-runtime`.
4. Delete the config file (`~/.config/patchcue/patchcue.toml`), the bare clones and `patchcue-runs/` beside them, and the install (`pipx uninstall patchcue`).

Uninstalling leaves every issue, label, branch, commit, PR and review comment on GitHub as it is.

## Tests

`python3 -m unittest discover -s tests` runs the full suite against a fake GitHub and a fake worker. It makes no GitHub change and starts no real agent.
