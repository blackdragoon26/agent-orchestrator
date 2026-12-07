# Fleet SQLite schema

[`fleet.py`](fleet.py) creates `fleet.db` in `FLEET_HOME`, which defaults to `~/.fleet`, and enables SQLite write-ahead logging (WAL). Attempt receipts and patch files live under `FLEET_HOME/attempts/<attempt_id>/`. Timestamps are Unix epoch seconds from `time.time()`.

The controller maintains the relationships between tables and assigns state values in Python. The schema declares primary keys and a default for `tasks.revisions`, with no foreign keys or state checks.

## `tasks`

| Column | SQLite type | Stored value |
| --- | --- | --- |
| `id` | `TEXT PRIMARY KEY` | Supplied or generated task ID |
| `repo` | `TEXT` | Resolved absolute path to the repository |
| `base` | `TEXT` | Git ref supplied at submission, `HEAD` by default |
| `base_sha` | `TEXT` | Commit ID resolved from `base` at submission |
| `task` | `TEXT` | Task instructions |
| `paths` | `TEXT` | Edit scope supplied to the worker and reviewer, typically comma-separated paths. Defaults to an empty string |
| `acceptance` | `TEXT` | Acceptance instructions supplied to the worker and reviewer. Defaults to an empty string |
| `work_limit` | `INTEGER` | Timeout in seconds for each worker or review invocation. Submission defaults to 1,800 seconds |
| `status` | `TEXT` | Current task state |
| `revisions` | `INTEGER DEFAULT 0` | Number of times the task has been requeued after a review failed to pass |
| `created` | `REAL` | Submission time used to order the queue |
| `last_feedback` | `TEXT` | Most recent review feedback or reconciliation escalation reason. Can be `NULL` |

## `attempts`

| Column | SQLite type | Stored value |
| --- | --- | --- |
| `id` | `TEXT PRIMARY KEY` | Attempt ID with a `worker_` or `review_` prefix followed by 12 hexadecimal characters |
| `task_id` | `TEXT` | Associated `tasks.id` |
| `kind` | `TEXT` | `worker` or `review` |
| `status` | `TEXT` | `launching`, `done`, or `ambiguous` |
| `started` | `REAL` | Time the controller recorded the launch intent |
| `ended` | `REAL` | Time the controller recorded completion or marked the attempt ambiguous. Can be `NULL` |
| `tree_id` | `TEXT` | Candidate Git tree ID. Set on the worker attempt after patch verification and on the review attempt at creation |
| `digest` | `TEXT` | SHA-256 hex digest of the verified candidate patch, recorded on the worker attempt |
| `verdict` | `TEXT` | JSON text containing the review result, recorded on the review attempt |

## `patches`

The controller records a patch after verifying that applying it to a fresh checkout of the base commit reproduces the captured tree. A task can have multiple patch rows, one per worker attempt that produced a verified candidate.

| Column | SQLite type | Stored value |
| --- | --- | --- |
| `attempt_id` | `TEXT PRIMARY KEY` | ID of the worker attempt that produced the patch |
| `task_id` | `TEXT` | Associated `tasks.id` |
| `base_sha` | `TEXT` | Commit the patch applies to |
| `tree_id` | `TEXT` | Git tree ID the patch must reproduce |
| `digest` | `TEXT` | SHA-256 hex digest of the patch bytes |
| `path` | `TEXT` | Path to `candidate.patch` in the worker attempt directory |

## Task state machine

| From | To | Condition |
| --- | --- | --- |
| Submission | `queued` | `submit` or `submit-batch` inserts a new task |
| `queued` or `review_pending` | `running` | A worker atomically claims the oldest eligible task by `created` |
| `running` | `reviewing` | The controller stores a nonempty patch that reproduces its captured tree |
| `running` | `rejected` | The worker produces an empty patch |
| `running` | `escalated` | The patch fails verification |
| `reviewing` | `ready` | The reviewer returns `"verdict": "pass"` |
| `reviewing` | `queued` | A review fails to pass with `revisions = 0`. The controller increments `revisions` and keeps the original `created` timestamp |
| `reviewing` | `escalated` | A review fails to pass again after the one allowed revision |
| Any state during claimed-task processing | `escalated` | An exception escapes claimed-task processing |
| `running` or `reviewing` | `escalated` | Reconciliation counts at least two `ambiguous` worker or review attempts for the task, including attempts marked in the same pass, and records the reason in `last_feedback` |
| `running` or `reviewing` | `review_pending` | Reconciliation counts fewer than two ambiguous attempts and finds an intact candidate patch |
| `running` or `reviewing` | `queued` | Reconciliation counts fewer than two ambiguous attempts and finds no intact candidate patch |

`export` requires `ready`. It selects the task's latest patch row by `rowid`, checks the on-disk bytes against `digest`, and leaves the task state as `ready`.

## Attempt kinds and statuses

- A `worker` attempt runs the worker adapter in a disposable Git checkout. Its `exit.json` records the exit code and output tails, with code `124` for a timeout. The controller proceeds to patch capture regardless of the exit code.
- A `review` attempt gives the reviewer the exact candidate patch and the task instructions, paths, and acceptance criteria. A timeout or unparseable review output becomes a `reject` verdict. The review result is written to `exit.json` and normally stored in `attempts.verdict`.

| Attempt status | Meaning |
| --- | --- |
| `launching` | The controller recorded the intent to launch before invoking the adapter |
| `done` | The controller wrote an `exit.json` receipt or found one during reconciliation. This includes timeouts and unsuccessful results |
| `ambiguous` | Reconciliation found a `launching` row without an `exit.json` and set `ended`. The attempt stays without an exit receipt and counts toward the task's interruption limit |

`run` invokes reconciliation before claiming new work. The `reconcile` command also runs it directly. When reconciliation finds an `exit.json` for a `launching` attempt, it marks the attempt `done` and sets `ended`. Any automatic retry creates a new attempt, and dispatch skips escalated tasks.
