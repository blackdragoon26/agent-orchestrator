# Shared fleet queue

One queue for every machine's workers. Runners pull work over HTTP; nothing is
pushed to a machine. Every piece is a new module next to `fleet.py`, which it
does not import or change. Python 3.10 standard library only.

| File | Role |
|---|---|
| `queue_store.py` | SQLite state (WAL, `BEGIN IMMEDIATE`): tasks, attempts, patches, benches, paused runners, runners seen |
| `queue_server.py` | HTTP front of the store, token roles, typed actions |
| `runner.py` | Pull-based runner: leases work or reviews, runs local adapters, posts results |
| `queue_export.py` | Fetches a ready task's reviewed patch and verifies it before writing anything |
| `queue_snapshot.py` | Read-only dashboard snapshot in the `agent-fleets` document shape |

## Task lifecycle

`queued` -> `running` (worker lease) -> `review_pending` (patch stored with its
tree id and sha256 digest) -> `reviewing` (review lease) -> `ready`.

- Reject: back to `queued` once with the reviewer's feedback, then `escalated`. The
  second worker starts with the rejected patch already applied, so it fixes that patch
  instead of writing it again. If the patch cannot be applied it starts clean.
- Retry (unparseable review or timeout): back to `review_pending`; three retries escalate.
- Escalate, a refused patch, or two expired leases: `escalated` (a person decides).
- A worker with no changes: `rejected`.
- Cancel: an idle task is `cancelled` at once with `cancel_confirmed` true. A
  running or reviewing task is cancelled when its runner reports back;
  `cancel_confirmed` is true only if the runner verified the adapter's process
  group is gone. Expiry, limits and placement failures cancel unconfirmed.

Leases last `--lease-seconds` (default 120) and runners heartbeat. A usage limit
benches the provider for every runner until the given time.

## Tasks from unpushed commits

Runners get code by fetching `origin`. When `base_sha` is on no branch that `origin` has now,
`fleet submit`, `submit-batch` and `fleet-submit` add `commits_b64`: a git pack of only
the objects `origin` lacks (`queue_commits.py`, at most 4 MB). The queue keeps it once per
project and base, the work and review leases carry it, and task lists never show it. A runner that
still misses the base after its fetch unpacks it into its clone, without creating a branch.
Nothing is pushed. So a second task can start from the first one's patch as soon as that
patch is committed in the submitter's checkout.

The pack is stored in `queue.db` and so ends up in its backups. A runner older than this
feature ignores it and reports `base commit missing`, as before. An older queue server
refuses it with `unknown keys`, so update the queue server before the command line.

## Review rule

A review lease goes to a provider other than the one that wrote the patch.
Self-review happens only for providers named in `--self-review`. Every review
records `self_review` (true, false, or null if unknown), and `APPLY.md` and the
snapshot show it, so a self-reviewed patch never looks cross-model.

A verdict is bound to the exact artifact: the tree id and digest of the patch
that was leased. Export returns that patch or nothing.

Before any review runs, the reviewing runner rebuilds the patch on `base_sha`
and requires the leased tree id, applies its own exclusions and symlink checks
to every changed path, then runs the acceptance command. Only if all pass does
the review adapter run.

## Stray files

Checked by the reviewing runner after the tree check and the exclusion checks, before
acceptance and before the review adapter (`runner.stray_files`, `runner.outside_paths`).

- ADDED files are hard-checked. A file is stray if it is outside the task's `paths` (when
  `paths` is given), or if it is a scratch/build file even inside `paths`: any path component
  starting with `.`, any component `__pycache__` or starting with `scratch`, or a name ending
  in `.orig`, `.rej`, `.bak`, `.swp`, `.pyc` or `~`.
- A `paths` entry covers itself and everything under it as a directory. Entries are separated
  by commas or whitespace.
- A file the task text names exactly (its full path as one word, ignoring surrounding quotes,
  backticks, brackets and trailing punctuation) is never stray.
- Any stray file rejects the candidate with `Stray files added (remove them): <path> (<why>), ...`
  and nothing else runs. The task gets its normal revision with that feedback.
- MODIFIED or DELETED files outside `paths` are not rejected. The reviewer sees
  `Modified outside declared paths (judge whether each change belongs to this task): ...`
  appended to the task text, and `review_input.json` carries them as `outside_paths`.

## Adapter exit 127

A worker or review adapter that exits 127 (command not found) is a placement failure on that
runner: no patch, no verdict, and the task stays available to other runners. An acceptance
command that exits 127 is treated like any other failed check, below.

A failed check is run again on the clean candidate. If it passes, the reviewer gets the
patch together with the first failure. If it fails again it is run once on the base, without
the patch. When the same tests, command or python module fail there for the same reason, the
task is escalated with "fails the same way without this patch": no redo is used and the patch
is kept, so `rereview` works once the machine is fixed. A task keeps its base commit, so when
the base itself is broken, fix it and submit again on the new commit. Everything else is a
reject as before: a timeout, a check that names nothing, a failure the task itself names, a
test that does not exist, and a check that took over 15 minutes, which is not repeated. A real failure therefore costs up to two more runs of the check. The full output of
every run is in the attempt folder as `acceptance-N.log`.

## Limits, wrong model and capacity

- A worker or review adapter run that FAILED (nonzero exit, not cancelled, not stale, not
  exit 127, not exit 86) and whose raw output matches the usage-limit pattern benches the
  provider for every runner: until 60 s after the reset time the CLI printed
  (`fleet.parse_reset` on the raw output), else for `FLEET_COOLDOWN` seconds (default 3600).
  The queue requeues a worker task (revisions unchanged) or puts a review back to
  `review_pending`. A successful run (exit 0) is never a limit, whatever it prints.
- Exit 86 from a worker or review adapter means the run used the wrong model. Its output is
  discarded: a worker run captures and posts no patch, a review run posts no verdict even if
  its stdout holds one. The provider is benched for `FLEET_MISMATCH_BENCH` seconds (default
  21600) and the runner prints the adapter's `MODEL MISMATCH` line (stderr first) to stderr.
  Exit 86 wins over usage-limit text in the same output.
- Before every lease request (worker and review leases alike) the runner checks free disk
  space and available memory in its `--home` (`preflight.check_capacity`; thresholds
  `FLEET_MIN_DISK_MB` and `FLEET_MIN_MEM_MB`). When short it requests no lease, prints one
  `runner: capacity short: ...` line to stderr, exits 1 with `--once`, and otherwise waits
  `--idle` seconds and checks again.
- Runner output tails in `exit.json` receipts, every `reason` posted to
  `/v1/attempts/<id>/review`, the acceptance `output_tail` in `review_input.json`, and the
  printed `MODEL MISMATCH` line are redacted with `redact.redact`. Patches are never redacted:
  they are reproduced byte for byte, digest and tree id included.

## Tokens and roles

`--tokens` is a JSON file, mode 0600, holding only sha256 hex digests:

    {"submit": ["<sha256>"], "actions": ["<sha256>"], "runners": {"<runner-name>": "<sha256>"}}

| Role | May |
|---|---|
| submit | create tasks, list and read tasks, list runners, export, typed actions |
| actions | list and read tasks, list runners, typed actions (the dashboard / collector) |
| runner | lease, heartbeat, post result, review, limit and placement for its own attempts |

Typed actions (`POST /v1/actions`): `pause_runner`, `resume_runner`, `requeue`,
`cancel`, `set_priority`. Unknown keys are refused, so no task text can travel
through the actions role.

Tokens travel only in `Authorization: Bearer`. Clients never follow redirects
and ignore proxy variables. The server logs route patterns, never raw paths.

## Running

Server (bind one Tailscale address; wildcard addresses are refused):

    python3 queue_server.py --host <tailscale-ip> --port 8787 \
        --home ~/.fleet-queue --tokens ~/.fleet-queue/tokens.json

Runner (one per machine; token file mode 0600):

    python3 runner.py --queue http://<tailscale-ip>:8787 --token-file ~/.fleet-runner.token \
        --providers vibe --projects ~/.fleet-runner/projects.json --home ~/.fleet-runner

- `projects.json`: `{"projects": [{"name": "sandbox", "path": "~/fleet-sandbox"}]}`.
  The queue names a project; the path always comes from this local file.
- Adapters come from `config/workers.json` (or `FLEET_CONFIG`): each worker's
  `worker` entry, and its `review` entry for reviews.
- Exclusions come from `config/exclusions.json` (or `FLEET_EXCLUSIONS`) through
  `guardrails.py`.

A machine with a GPU that comes and goes: see `docs/gpu-runner.md`.

Export a ready task (submit token):

    python3 queue_export.py --queue http://<tailscale-ip>:8787 --token-file ~/.fleet-submit.token \
        --id <task> --out /tmp/export-<task> --repo ~/fleet-sandbox

Dashboard snapshot (read-only, on the queue machine):

    python3 queue_snapshot.py --home ~/.fleet-queue

## Known limits

- Exclusions check the paths a patch changes. They are not a sandbox: an
  adapter runs as the runner's user and can read anything that user can,
  including the runner token file.
- Acceptance commands come from the queue and run as bash on reviewing runners.
  The submit token is therefore equivalent to shell access on every runner.
- `queue_snapshot.py` reads tables directly; it must stay in step with the
  `queue_store.py` schema.

## Tests

    python3 -m unittest test_queue_store test_queue_server test_runner test_queue_export test_queue_snapshot

`test_runner.py` uses `fleet_testenv.guard` and `guardrails.py` from this repo.
