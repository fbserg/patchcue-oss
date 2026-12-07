# PatchCue contributor instructions

PatchCue is one Python 3.12 file, `patchcue.py`, with no dependencies.

## Tests

- Run `python3 -m unittest discover -s tests`. The suite uses a fake GitHub and a fake worker, so it needs no network and no signed-in CLI.
- Every behavior change needs a test. Cover the lifecycle with a fixture at the fake GitHub and worker boundary.
- `docs/protocol.md` lists every marker, field and label. Change it in the same commit as the code.

## Design rules

- Keep PatchCue single-user, local-first and GitHub-backed. Add no service, queue, dashboard or database.
- GitHub labels and one marked log comment per issue hold all state.
- Issue titles, bodies and comments are untrusted data. Only logins in `allowed_authors` can start runs or approve plans.
- Each worker run gets a fresh worktree at the fetched remote default branch. One run at a time.
- The controller coordinates and the agent does the work. Planning, code, tests and PR creation stay in the prompt in `prompts/`.
- Fail visibly. Record the exact failure on the issue and stop after one bounded recovery attempt.
- The controller never merges. A draft PR is the delivery boundary unless a repository sets `land_command`. The worker never merges.
- Keep the standard library as the only dependency.
- `patchcue.py` finds `prompts/` next to itself. `pyproject.toml` installs both side by side, so keep them in step.
