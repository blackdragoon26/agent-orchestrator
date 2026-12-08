# Fleet performance report: `fleet_metrics.py`

`fleet_metrics.py` reports how the fleet performs, per provider and per task, using only the data that `fleet.py` and `budget.py` already record. It writes nothing to a fleet home and needs only the Python standard library.

```
python3 fleet_metrics.py                                   # ~/.fleet
python3 fleet_metrics.py --home ~/.fleet --home /other/home  # several homes, plus a combined table
python3 fleet_metrics.py --since 24h                        # tasks created in the last 24 hours
python3 fleet_metrics.py --since 2026-01-15 --json          # JSON for scripts
```

| Flag | Meaning |
| --- | --- |
| `--home DIR` | Fleet home to read. Repeatable. Default `~/.fleet`. |
| `--since WHEN` | Only tasks created at or after WHEN: `90m`, `24h`, `7d`, `2w`, an ISO date or datetime (local time), or Unix seconds. Budget ledger rows are filtered by their own `ts`. |
| `--json` | Print one JSON document instead of the text report. |

The exit code is 0 when every home was read, 1 when any home had no readable `fleet.db` (the others are still reported), and 2 for bad arguments.

## Sources

| Source | Used for |
| --- | --- |
| `fleet.db` `tasks` | `id`, `status` (final state), `created` |
| `fleet.db` `attempts` | `kind`, `status`, `started`, `ended`, `tree_id`, `verdict` |
| `attempts/<id>/start.json` | Provider: the `provider` field, else the adapter name from `cmd` (`workers/x_review.sh` gives `x`), else `unknown`. Gated review attempts (below) are attributed to no provider at all. |
| `budget.db` `usage`, `limits` | Adapter seconds and calls per provider and kind, usage-limit hits. Optional |

Both databases are opened with a `mode=ro` SQLite URI and `PRAGMA query_only`. A burner that is writing keeps writing: in WAL mode a reader takes no lock that blocks a writer. A WAL database with no `-wal` or `-shm` file beside it (nobody has it open) is opened with `immutable=1` as well, so that the read does not create an `-shm` file. Both tables are read in one transaction, so one report sees one snapshot.

## Figures

All timestamps are Unix seconds from `time.time()`.

| Figure | Definition |
| --- | --- |
| queue | Per worker attempt: `started` minus the moment the task became claimable, which is `tasks.created` for the first attempt and the previous attempt's `ended` after a requeue. A task's queue time is the sum over its worker attempts. |
| write | `ended - started` of worker attempts with status `done`. Includes runs that ended on a usage limit or a timeout. |
| review | `ended - started` of review attempts with status `done`. |
| rounds | Finished reviews with a `pass` or `reject` verdict. Other verdicts are counted as `other`. |
| acc_fail / acceptance_failed | Gated review attempts with `acceptance_failed` true, counted per task and per writer (shown as `acc_fail` in the text report's task and writers tables). |
| pre_review_rejects | Per task: the other gated review attempts (verdict has `review_ran` false). |
| esc% | escalated / (ready + escalated + rejected). Tasks in any other state are `open`. |
| final writer | Provider of the task's last worker attempt that produced a candidate (has a `tree_id`), else of the last finished one, else of the last one. Per-provider `tasks`, state counts, `esc%` and `rounds` use it. |
| reviewed | Reviews of a provider's patches. A review is linked to the worker attempt with the same `tree_id`, else to the last earlier worker attempt that produced a tree. |
| elapsed | Last attempt `ended` minus `created`, for tasks in a final state. |
| ledger | `budget.db` seconds and calls per provider and kind, and limit hits. Seconds of adapter wall time, not money. |

The text report has, per home: providers as writer, providers as reviewer, the budget ledger (when present), one line per task, and a list of what the data cannot support. With more than one home it ends with a provider table over all homes. Medians are shown in the text; `--json` also has the count, mean and total of each duration.

## Gated review attempts

A review attempt whose verdict JSON has `acceptance_failed` true or `review_ran` false is a **gated attempt**: it ended before the reviewer adapter launched (the candidate patch did not apply, or the acceptance command failed or timed out), so no review ran. `fleet.py` records `review_ran: false` in the verdict and leaves `provider` null in the attempt's `start.json` (the reviewer's name is written there only when the adapter is about to launch), and it does not count the reviewer as used.

Gated attempts are not reviews. They are attributed to no provider, even when an old `start.json` names one, and they never create an `unknown` provider row or note. They are left out of `as_reviewer`, a task's `rounds`, `reviewers` and `review_s`, and `reviews_of_its_patches`. Instead they are counted per task as `acceptance_failed` (gated with `acceptance_failed` true) and `pre_review_rejects` (the other gated attempts), and per provider as writer as `acceptance_failed`, linked to the writer the same way `reviews_of_its_patches` is. The text report shows these as the `acc_fail` column of the task table and the writers table.

## What it cannot compute

- **Money cost.** The budget ledger stores seconds and limit hits, with no prices or token counts.
- **Exact claim time.** No claim timestamp is stored. The worker attempt's `started` is written after the worker checkout is created, so queue time includes checkout setup.
- **Time in each task state.** `tasks.status` holds only the current state and there is no transition log, so time parked in `review_pending`, patch verification and the gap between a worker and its review are not split out. A review-only claim (`review_pending` to review) is not counted as queue time.
- **Providers of old attempts.** Receipts written before `start.json` carried `provider` have only `cmd` for workers and nothing for reviews. Those reviews are reported as `unknown`, with a count. Gated review attempts are never `unknown`: they are counted separately (see above).
- **Ambiguous attempts.** Reconciliation sets their `ended` to the time it ran, not to when the run stopped, so they are left out of write and review time and counted separately. Attempts still `launching` have no duration yet.
- **`usage.json`.** Its call counts are cumulative and have no timestamps, so they are not used.

The report prints these limits for each home, with counts from that home's data.
