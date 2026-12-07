# Fleet operator guide

Run the examples from the directory containing `fleet.py`. Use the same `FLEET_HOME` for submission, execution, status, and export.

## Submit tasks

```sh
python3 fleet.py submit --repo /path/to/repo --task 'Update the operator guide' \
  --paths 'docs,README.md' --acceptance 'test -f docs/usage.md' \
  --work-limit 1800 --id update-guide
python3 fleet.py submit-batch --repo /path/to/repo --file tasks.jsonl
```

- `submit` requires `--repo` and `--task`. `--paths` supplies a comma-separated scope and `--acceptance` supplies a check to the adapters. `--work-limit` sets the timeout in seconds for each worker or review attempt (default `1800`). Omit `--id` to generate one. An existing ID is left as-is.
- `submit-batch` requires `--repo` and `--file`. The file contains one JSON object per line with required `task` and optional `id`, `paths`, `acceptance`, and `work_limit`. Blank lines and lines starting with `#` are ignored. Existing IDs are skipped.

  ```json
  {"id":"fix-guide","task":"Correct the install command","paths":"docs","acceptance":"test -f docs/install.md","work_limit":600}
  ```

Both commands accept `--base REF` (default `HEAD`) and resolve it to a commit at submission time. All tasks in a batch share that commit.

## Run and retry

```sh
python3 fleet.py run
python3 fleet.py run --once
python3 fleet.py run --pool 2
```

`run` reconciles interrupted attempts at startup, then drains the queue with one worker by default. `--pool N` sets the number of concurrent workers, with a minimum of one. `--once` handles at most one task and takes precedence over `--pool`.

`burn --forever` and `requeue` are unavailable in this checkout. `run` exits when the queue is empty. Fleet automatically requeues a task after its first review rejection and escalates it after a second. To retry a terminal task manually, submit it with a fresh `--id`.

## Inspect and export

```sh
python3 fleet.py status
python3 fleet.py status --id update-guide
python3 fleet.py export --id update-guide --out /path/to/export
```

`status` lists tasks and their attempts. Use `--id` to view one task. `export` requires `--id` and accepts only `ready` tasks. It verifies the stored patch digest, then writes `change.patch` and `APPLY.md` to `--out` (default `$FLEET_HOME/export/<id>`). Follow `APPLY.md` to apply the patch yourself.

## Environment variables

| Variable | Effect |
| --- | --- |
| `FLEET_HOME` | State directory for `fleet.db`, attempt artifacts, and default exports. Defaults to `~/.fleet`. |
| `ORCH_WORKER_CMD` | Bash adapter script path. Defaults to `workers/codex.sh` beside `fleet.py`. Receives the worktree path and prompt file path. |
| `ORCH_REVIEW_CMD` | Bash adapter script path. Defaults to `workers/codex_review.sh` beside `fleet.py`. Receives the review input JSON file path and prints a JSON verdict. |
| `FLEET_COOLDOWN` | Unused by this checkout. |
