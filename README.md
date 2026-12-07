# Fleet

Fleet is a personal coding-agent orchestrator. Its local Python controller queues work in SQLite, runs coding agents in disposable Git worktrees, and exports reviewed patches for a human to apply. See [DESIGN.md](DESIGN.md) for the broader design.

## Roles

- **Human (Sankalp)** sets goals and scope, applies approved patches, verifies the resulting tree, commits, pushes, and opens PRs.
- **Boss (Claude)** plans tasks with a pinned base, file scope, acceptance check, and time limit.
- **Controller (`fleet.py`)** records jobs and attempts, dispatches adapters, and enforces the review gate.
- **Runner and worker** prepare a disposable checkout, make the requested edits, and capture the patch and logs. Codex is the default worker.
- **Reviewer (Judge)** evaluates the exact patch in a fresh, read-only session. The design calls for Claude. The bundled default is Codex.
- **Critic** is an optional second opinion in the design with no authority to override the reviewer.

## Phase 1

1. Submit a small task. The controller resolves the base ref to a commit and records each attempt before launch.
2. The time-limited worker edits a detached worktree. The controller captures the full patch, including new files, hashes it, and verifies that applying it to the pinned base reproduces the expected tree.
3. The reviewer gets the exact patch and acceptance criteria. A pass makes the task `ready`. A review failure requeues it once, then a second failure escalates it. Before dispatch, `run` marks interrupted worker and review launches without an exit receipt `ambiguous` and counts them per task. After one interruption, the task returns to `review_pending` with an intact candidate patch or to `queued` otherwise. At two or more interruptions, reconciliation records a reason and escalates the task, ending automatic retries.
4. Export the approved patch. The human follows `APPLY.md` in a trusted checkout, verifies the tree, and runs the acceptance check. The current controller passes the check to the adapters as text.

## Submit, run, and export

Requires Python 3, Git, Bash, and an authenticated `codex` CLI for the default adapters. State defaults to `~/.fleet`. Set `FLEET_HOME` to use a different directory.

```sh
python3 fleet.py submit --repo /path/to/repo --base HEAD --id docs \
  --task 'Document local setup in README.md' --paths README.md \
  --acceptance 'test -f README.md' --work-limit 600
python3 fleet.py run --once
python3 fleet.py status --id docs
python3 fleet.py export --id docs
```

`run --once` processes at most one queue entry. `run` drains the queue. Export writes `change.patch` and `APPLY.md` under the state directory's `export/<id>` by default. Use `--out` to choose a destination.

## Adapter contract and safety

Set `ORCH_WORKER_CMD` to a Bash script invoked as `bash <adapter> <checkout> <prompt-file>`. Read the prompt, edit only the requested files in the checkout, and return the worker CLI's exit status. The controller records the exit status and output tails and captures the Git diff.

`ORCH_REVIEW_CMD` selects a Bash script that takes a JSON file path. The file contains `task`, `acceptance`, `paths`, and `patch_file`. Print `{"verdict":"pass"}` or `{"verdict":"reject","reason":"..."}` as the final line.

Agents never commit or push. Every exported patch must pass review, and export verifies its stored digest. Have any changed integrated contents reviewed again. The human alone applies and pushes the approved changes.
