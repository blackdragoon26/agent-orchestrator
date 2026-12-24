# Fleet operator guide

The commands and settings for daily use. New here? Start with the [README](README.md).

**The shared queue** (what you want)

- [Daily driver: the shared queue from your laptop](#daily-driver-the-shared-queue-from-your-laptop)
- [fleet tui (interactive dashboard)](#fleet-tui-interactive-dashboard)
- [Environment variables](#environment-variables), for both systems

**The old local system** (`fleet.py`, one machine, no server)

- [What it is](#the-old-local-system) and [its subcommands](#fleetpy-subcommands)
- [The burner](#the-burner)
- [Provider selection and review](#provider-selection-and-review)
- [Usage limits](#usage-limits-and-benching), [sign-in check](#sign-in-check) and [outages](#provider-outages-the-breaker)
- [Guardrails](#guardrails-configexclusionsjson), [project memory](#project-memory) and [verdicts](#verdicts-and-task-lifecycle)
- [Budget ledger](#budget-ledger), [tools](#tools) and [which commands write state](#which-commands-write-state)

## Daily driver: the shared queue from your laptop

**Setup once.**

1. Keep a client checkout of this repo on your laptop and add its `bin/` directory to `PATH`, so `fleet` runs `bin/fleet` (a thin wrapper around `fleet_queue_cli.py`).
2. Create the submit token file `~/.fleet-client/submit.token` with mode `0600`. Put only its `sha256` hex digest into the `"submit"` list of the queue server's `tokens.json`.
3. Create `~/.fleet-client/config.json` with mode `0600`:

   ```
   {
     "url": "http://QUEUE_HOST:8787",
     "token_file": "~/.fleet-client/submit.token",
     "projects_file": "~/.fleet-client/projects.json"
   }
   ```

`FLEET_QUEUE_URL`, `FLEET_QUEUE_TOKEN` and `FLEET_QUEUE_PROJECTS` override individual keys. Never put the real address of your queue in docs.

**Daily loop.**

```sh
fleet project add /path/to/repo
fleet project list
fleet submit --repo /path/to/repo --task 'Describe the change' --paths 'src' --acceptance 'python3 -m unittest'
fleet submit-batch --repo /path/to/repo --file tasks.jsonl
fleet status
fleet runners
fleet tui
fleet watch --id TASK_ID
fleet export --id TASK_ID
fleet apply TASK_ID
fleet apply TASK_ID --commit -m 'Short imperative summary'
fleet apply TASK_ID --onto-head
fleet cancel --id TASK_ID
```

**What `fleet apply` checks.** Before touching the repo, `fleet apply` (`queue_apply.py`) verifies the downloaded patch's `sha256` digest, requires a clean git work tree top-level with no merge/rebase/cherry-pick in progress, confirms `base_sha` is present locally and that applying the patch reproduces the reviewed `tree_id` (tree match), requires `HEAD == base_sha` unless `--onto-head` is passed (which three-way applies onto a descendant `HEAD` and notes that the result is not tree-verified), and requires a `"test"` command in the local projects file entry. By default it leaves changes staged (`--commit -m MSG` commits with `git commit -s`). Next it runs the project's `"test"` command from the local projects file. On apply failure, tree mismatch, or test failure/timeout, it automatically undoes only the patch's touched paths back to the clean starting state (exit 1, or exit 3 if undo cannot prove a clean tree and unchanged `HEAD`). Optional `"after_apply"` post-apply hooks (`if_changed` globs and `run` command) come from the local projects file only, never from the queue; if a hook fails after tests pass, changes are kept (exit 4).

**Phone alerts.** `queue_notify.py` runs next to the queue server (reading `queue.db` read-only via `--home`), loads the ntfy URL from a `0600` file (`--url-file`, created with `--new-url-file`), and sends alerts on `ready`, `escalated`, and `rejected` containing only the task id, status, and project (plus `fleet apply <id>` on `ready`). Never put the ntfy URL on a command line or in a log.

**Projects on runners.** `fleet project add` registers a project on the queue and maps a local repo (or `--clone-to DIR`) in your local projects file; `fleet project list` shows registered projects and runner readiness. Runners with `--allowed-remotes` auto-clone registered URLs into `--clone-dir` (default `~/fleet-projects`) only when the URL matches one of their configured `https://.../` prefixes. Per-runner `"roles"` (`work`, `review`) and `"acceptance_prefix"` (e.g. `nice -n 10 env CARGO_BUILD_JOBS=2`) live in that runner's own `--projects` file. A manual entry in the runner's projects file stops auto-cloning for that project, so add it after the runner has cloned the repo. Starting `queue_server.py` with `--require-known-project` makes the queue refuse tasks for unknown projects.

**Escalated tasks.** Check the task state with `fleet status --id TASK_ID` (which prints the task id, status, and each attempt's kind, runner, provider, and `self_review`), and read the full escalation or rejection reason from the queue API (`GET /v1/tasks/<id>`) or the dashboard. Then fix the spec and submit a new task id: `fleet requeue` resets the task as-is and cannot carry new feedback.

## fleet tui (interactive dashboard)

`fleet tui` opens a full-screen Textual dashboard of the shared queue, laid out for reading at a glance:

- **Top line** -- ` fleet ` plus one short summary: `<queue host> shared · N online · N writing · N reviewing` (plus `· N escalated` when any) and the age of the data on screen, `updated 12s ago` (shortened to `12s ago` on narrow screens, `updated -` before the first successful load, `updated 12s ago (stale)` after a failed refresh). No counts block.
- **Project sidebar (left, scrollable)** -- one line per project (`all` plus every project name) with a small badge counting its active tasks (`queued`/`running`/`reviewing`/`review_pending`/`escalated`). Home/End/PgUp/PgDn and the mouse wheel scroll it; clicking a line selects that project. `p` still cycles projects, but the sidebar is the primary control. Its width is computed from the longest project name currently listed (inner width = longest name + badge column, clamped to 12..30, plus border/padding), so long names like `agent-orchestrator` are shown in full instead of truncating to `agent-…`; on a small screen the width is capped so the sidebar never eats the graph (at 80x24 it stays at the default 16). A name longer than the clamp still truncates with `…`, but only then. The last line is `+ new project` (the `+` key opens the same modal), laid out at the sidebar's full content width so it never clips.
- **Graph (middle)** -- one box per runner machine, drawn with box borders and the runner name in the top border. Each provider slot is one line: a coloured state dot, the provider's short coloured text tag (`vibe`, `gemini`, `claude`, or the raw provider clipped to 6 chars; the single-cell badge glyph `◆`/`✦`/`✳` is only the last resort where even the tag cannot fit, and a rendered logo may replace the tag), plus at most one word (`writing`, `reviewing`; idle slots show only the dot). Below the slots, the bars line is labelled: `cpu ■■□□□  mem ■□□□□` (`load1/cpu_count` and `(mem_total-mem_available)/mem_total` as 5-cell bars, `■` filled, `□` empty, grey with the labels kept when the runner reports no metrics; `#`/`.` in `--ascii` mode; on two lines when the box is too narrow for both). A live task (running/reviewing) is a drawn line from the writer's box to the reviewer's box, with a travelling dot while it runs; the line carries a short badge label -- the task's 1-based number in the list (or its id when the id is already short) -- never a truncated id. When the visible task list is empty, the middle shows one centred line `nothing running` (plus a small `filter: running` hint when the running tab is hiding rows).
- **DETAILS (right, fixed 40 columns)** -- for the selected task: `#N <id>` (the same number the arrow badge shows), then one short line per field, no sentences, no wrapping: `project`, `writer` (runner + provider), `reviewer`, `state` (the one word), `revs`, `age` (how long ago the current state began, e.g. `5m ago`; `running` shows a live attempt's duration), `spec`, `paths`, `acceptance`, `verdict`, `feedback`, `apply`, `attempt`, and the log tail. For a selected machine: runner, arch, `state` in human words (`online · healthy · writing`, `online · degraded · paused`, `offline` -- never `True`/`False`), the precise `load  3.20/8 (40%)` and `mem  24.0/32.0 GB (75%)` numbers behind the glance bars (`?` when unknown, percentage skipped then), roles, projects and its active task(s); for an agent line: agent, model, `state` (`online · healthy · writing`), role, status, task, attempt, elapsed plus its task. Every line fits the panel, one line, no wrapping.
- **Task list (bottom, full width)** -- one row per task, exactly one line tall, never wrapped: `● 1 task-id  writing  worker1  5m ago` (state dot, 1-based number, id, state word, the current actor -- writer, or reviewer while reviewing, `-` when there is none, so rows always align -- and the right-aligned 8-cell age). Long ids truncate with `…` at a whole word, never mid-name. When the visible list is empty (no tasks, or the current filter/project matches nothing), the panel instead shows a `last finished` heading and the last 5 finished tasks newest first (`applied`/`cancelled`/`dropped`/`rejected`/`ready`/`done`, taken from the full task list, ignoring the project filter), in the same row format.
- **Status line (just above the footer)** -- exactly one dim line, carrying the last status: apply arm/confirm results, refresh errors, and cockpit errors from the conversation screens.
- **Footer** -- exactly one line: `?: help  v: chat  s: settings  +: new project  m: metrics  f: filter [running]  c/r/e: task  l: log  P/U: machine  p: project  a: apply  q: quit`.
- **Help overlay (`?`)** -- keys, the dot/colour legend (`●` ok, `◐` busy, `!` needs you, `○` idle/done; green ok, yellow in progress, red escalated/needs-you, grey done/idle), the provider tags, and the image fallback note. `?` or Esc closes it; the task list keeps its filter state across the toggle.

Clicking a machine box (border, title or empty area), a drawn arrow, an agent line inside a box, a sidebar project line or a task row all fill DETAILS. Keys: `v` opens the cockpit conversation list for the current project filter (see "Cockpit" below), `s` opens the AI settings screen (which provider, model and effort each role runs on -- see "Swappable AI" below), `f` cycles the task filter `running -> recent -> all -> running` (the visible tabs; `running` = `queued`, `running`, `reviewing`, `review_pending`, `escalated`, the same set the per-project badge counts; `recent` = tasks with activity in the last 24 h; `all` = everything; the old name `active` still reads as `running`), `p` cycles the project, `a` applies the selected `ready` task (two presses: the first arms and says what would be applied, the second confirms and runs it off the event loop), `enter` jumps to the log tail of the selected task, `P` pauses the selected machine and `U` resumes it (both two presses, like `c`: the first shows the server's summary in the status line, the second confirms; Esc, a selection change or any other key aborts), `q` quits. A paused machine's box shows the state word in its title (the runner name followed by `paused`).

**Provider tags and logos.** Each provider slot line carries the provider's short coloured text tag -- `vibe` (mistral), `gemini`, `claude`, or the raw provider lowercased and clipped to 6 chars when unknown -- coloured with the brand colour, so the fallback is readable on its own even where logos never render (e.g. a Mac terminal without a graphics protocol). The tag is the default; a real logo replaces it only when `textual-image` is installed and the terminal reports kitty graphics or iTerm2 inline images. `textual-image` is an optional import -- when the package or the graphics protocol is missing the tag path runs silently -- and `FLEET_TUI_IMAGES=0` forces it (used by tests). The single-cell badge glyphs (`◆` mistral, `✦` gemini, `✳` claude, `?` unknown) remain only as the last resort where even the tag cannot fit.

**TUI setup.** The dashboard needs `textual` 8.2.8 in a dedicated `uv` venv -- no pip, no sudo:

```sh
uv venv ~/.local/share/fleet-tui-venv
uv pip install --python ~/.local/share/fleet-tui-venv/bin/python textual==8.2.8
# optional, for real provider logos in kitty/iTerm2 terminals:
uv pip install --python ~/.local/share/fleet-tui-venv/bin/python textual-image
```

`bin/fleet` runs the `tui` subcommand with `~/.local/share/fleet-tui-venv/bin/python` when that file exists and is executable, and with plain `python3` otherwise (every other subcommand always uses `python3`); if the TUI cannot start, `fleet_queue_cli.py` prints the actual failing import. Put `fleet` on your `PATH` with a symlink:

```sh
ln -s ~/fleet-run/bin/fleet ~/.local/bin/fleet
```

The screen is legible at 140x44 and usable at 100x30 and 80x24. Set `FLEET_TUI_IMAGES=0` to force the coloured provider text tags (e.g. in a plain pty or for screenshots).

**Refresh and the local snapshot cache.** The UI thread never waits on the queue: on startup the dashboard paints immediately from a local snapshot cache, then a single background fetcher polls the queue (default every 2 s, `--refresh SECONDS`) off the UI thread and updates the widgets in place; a tick that fires while a fetch is still running is dropped, never queued. The top line shows when the data was last loaded (`updated Xs ago`, recomputed every 0.25 s). The `f` (state filter) and `p` (project) keys re-derive the visible rows from the data already in memory and repaint instantly -- they never hit the queue.

The cache lives in `~/.cache/fleet-tui/snapshot.json` and stores only the last raw payload the queue returned (`tasks`, `runners`, `projects`, exactly as the client returned them) plus a `fetched_at` timestamp and a `version` -- never a token, a URL with credentials, or an environment dump. It is written atomically (temp file + rename) after every successful refresh, so a failed write leaves the previous snapshot in place. To use another location (tests do this), set `FLEET_TUI_CACHE_DIR=/some/dir`; to wipe the cache entirely: `rm -rf ~/.cache/fleet-tui` (the TUI then just starts empty and fills in after the first refresh).

### Cockpit: projects and conversations in `fleet tui`

The TUI has a second half, the **cockpit**: a conversation with an agent that knows one project. Press `v` on the fleet view to open the conversation list for the current project filter (or `all projects`); in the list, `n` starts a new conversation (type the first message, Enter creates it and lands you in the chat), `enter`/click opens one, `r` reloads, `esc` goes back. One conversation is the pinned **boss**: it is always shown at the top of the list in every project view, marked with a leading `*`. In the chat, Enter (or the `send` button) sends the message, `esc` returns to the list. A conversation is a Vibe session on the cockpit server, resumed per message: every send posts the message to the same server-side session, so the agent keeps the project context across messages. The chat also lists the tasks created from that conversation as one `tasks: <id> <state word>, ...` line (newest last, at most 5; tasks the queue no longer knows are skipped). Inside the session, tasks are submitted with the guarded `fleet-submit` helper (installed by the cockpit server into `~/.vibe-cockpit/bin`), never with `git`, `fleet` or `curl` — see `docs/cockpit.md`. The status line just above the footer shows cockpit errors (`busy: still working` after a 409 retry, `error: ... - keep typing to retry` otherwise) as well as apply/arm/pause statuses.

The cockpit is configured in `~/.fleet-client/config.json` with two optional keys (both strings, `~` expanded, validated like the others): `"cockpit_url"` (the cockpit server base URL, e.g. `http://COCKPIT_HOST:8788`; when absent or blank, `c` shows `cockpit not configured: add "cockpit_url" to ~/.fleet-client/config.json` and the fleet view is unaffected) and `"cockpit_token_file"` (defaults to the regular `token_file`). The environment overrides win as with the other keys: `FLEET_COCKPIT_URL` overrides `cockpit_url` and `FLEET_COCKPIT_TOKEN` overrides `cockpit_token_file`.

### Swappable AI: the `s` settings screen

`s` on the fleet view opens the AI settings: one scope at a time -- `global
(default)` or any registered project -- and one row each for the three roles,
`boss` (this chat), `worker` (writes the code) and `critic` (reviews it). Up/down
picks the row, left/right cycles the value under the cursor, Tab moves between
the provider, model and effort cells, `enter` saves, `R` drops a project's
overrides (back to the global defaults) and Esc closes. Only what the catalog
allows is ever offered: a role is cycled through the providers and models that
declare it (Claude is a critic only, so the worker never sees it) and a model
through the effort levels it takes. The save goes through
`PUT /v1/settings/ai` off the UI thread and confirms with `saved - applies on
next message/task`: no restart, the change is read on the very next message or
task. Esc during a save closes the screen cleanly, and the answer, when it
lands, paints nothing. The chat header (`#chat-model`, beside the title) shows
the model that is answering right now -- the live `boss` setting, or
`mistral-large-4-0` after a fallback -- so a switch or a fallback is visible
without opening anything.

## The old local system

Everything from here on is about `fleet.py`, the first version, except where it says otherwise. It still works, but new things go into the shared queue.

`fleet.py` queues tasks in SQLite, runs a worker adapter in a disposable `fleet-wt-*` git worktree, captures the result as a patch bound to (base commit, tree id, digest), has a reviewer review the integrated result, and exports the approved patch. You apply and commit it yourself; the tool never pushes or publishes anything.

Run the examples from the directory containing `fleet.py`. Use the same `FLEET_HOME` for submission, execution, status, and export. One `FLEET_HOME` is the shared queue across machines; `control_server.py` serves its task status over HTTP on the control plane and `status_page.py` renders a static snapshot of it.

Only `fleet.py`, `gc.py`, `metrics.py`, and `status_page.py` are argparse CLIs: they print their options with `--help`. The other scripts are not. `budget.py --help` just runs its report (and creates `budget.db`); `config_validate.py`, `guardrails.py`, `memory.py`, and `events.py` ignore extra arguments and run their own main; `preflight.py` takes positional arguments.

## fleet.py subcommands

```sh
python3 fleet.py submit --repo /path/to/repo --task 'Update the operator guide' \
  --paths 'docs,README.md' --acceptance 'test -f docs/usage.md' \
  --work-limit 1800 --id update-guide
python3 fleet.py submit --repo /path/to/repo --base main --task 'Fix the install command'
python3 fleet.py submit-batch --repo /path/to/repo --file tasks.jsonl
python3 fleet.py run
python3 fleet.py run --once
python3 fleet.py run --pool 2
python3 fleet.py burn --pool 4 --forever
python3 fleet.py burn --pool 4 --cooldown 300
python3 fleet.py requeue --status escalated
python3 fleet.py requeue --id update-guide
python3 fleet.py close --id update-guide --as applied
python3 fleet.py close --status rejected --as dropped
python3 fleet.py status
python3 fleet.py status --all
python3 fleet.py status --id update-guide
python3 fleet.py export --id update-guide --out /path/to/export
python3 fleet.py reconcile
python3 fleet.py watch
python3 fleet.py watch --only codex
python3 fleet.py watch --since 3600 --backlog 8000
```

- `fleet.py submit` requires `--repo` and `--task`. Optional: `--base REF` (default `HEAD`, resolved to a commit at submission time), `--paths` (comma-separated scope), `--acceptance` (shell check), `--work-limit SECONDS` (timeout per worker or review attempt, default 1800), `--id` (generated from the payload when omitted). Submit is idempotent: an existing ID is left as-is. The repo path is checked against the exclusions first; an excluded repo exits 1 without writing anything.
- `fleet.py submit-batch` requires `--repo` and `--file`; `--base` as above. The file is JSON Lines with required `task` and optional `id`, `paths`, `acceptance`, `work_limit`, `writer`. Blank lines and lines starting with `#` are skipped; existing IDs are skipped.

  ```json
  {"id":"fix-guide","task":"Correct the install command","paths":"docs","acceptance":"test -f docs/install.md","work_limit":600}
  {"id":"guide-by-vibe","task":"Reword the install command","writer":"vibe"}
  ```

  `writer` pins the task to one provider: it must be the name of an enabled worker at submit time (one of the names in the workers config, so `FLEET_CONFIG` is honored; under the `ORCH_WORKER_CMD` override only `single` is valid). A missing key, JSON `null` or `""` means unpinned. An unknown or disabled writer name, or a value that is not a string (number, list, object, whitespace-only string), refuses the whole file before anything is written to `fleet.db`: exit nonzero, one error line on stderr naming the task id and the writer, and no task from that file is queued.

- `fleet.py run` reconciles interrupted attempts at startup, then drains the queue. `--pool N` sets the number of concurrent workers (default 1, minimum 1); `--once` handles at most one task and takes precedence over `--pool`. It prints "no queued tasks" and exits when nothing is queued.
- `fleet.py burn` drains in passes. `--pool N` (default 5), `--cooldown SECONDS` (the sleep between burn passes, default `FLEET_COOLDOWN` or 1200), `--forever` (keep looping even when the queue is empty; without it, burn exits once nothing is left queued). `--cooldown` is only that sleep; how long a provider stays benched after a usage limit is `FLEET_COOLDOWN` (see "Usage limits and benching").
- `fleet.py requeue` with `--status STATUS` (default `escalated`) or `--id ID` sets the tasks back to `queued` with `revisions=0` and clears their interrupted count: attempts marked `ambiguous` become `ambiguous_cleared`, so reconcile no longer counts them toward escalation. A writer pin survives requeue, and so does a rejected revision: a pinned task's next revision is written by the same provider again.
- `fleet.py close` writes to `fleet.db` to retire tasks. Specify exactly one of `--id ID` for a single task or `--status STATUS` for every task in that state. You can close tasks that are `queued`, `review_pending`, `ready`, `escalated`, or `rejected`. Use `--as applied` after applying the change by hand, or `--as dropped` to discard the task. The default is `dropped`. Use `requeue --id ID` to reopen a closed task.
- `fleet.py status` lists tasks and their attempts, hiding `applied` and `dropped` tasks by default. Use `--all` to include them or `--id ID` to show a specific task regardless of its state. A pinned task's line ends with ` writer=<name>`; unpinned tasks show nothing extra.
- `fleet.py export` requires `--id` and accepts only `ready` tasks. It verifies the stored patch digest, then writes `change.patch` and `APPLY.md` to `--out` (default `$FLEET_HOME/export/<id>`). Read `APPLY.md`: it walks you through branching at the base, applying the patch, checking the tree id, running the acceptance check, and committing with `git commit -s`. Pushing is yours.
- `fleet.py reconcile` resolves attempts left `launching` by a crash: with an `exit.json` receipt they become `done`, otherwise `ambiguous`. Running or reviewing tasks go back to `queued` (or `review_pending` when an intact candidate patch exists), or `escalated` after 2 ambiguous attempts.
- `fleet.py watch` tails the live logs under `$FLEET_HOME/live`. `--only PROVIDER` (codex, vibe, antigravity), `--since SECONDS` replays logs touched in the last N seconds (default 600), `--backlog BYTES` of each recent log to replay (default 4000). It does not open `fleet.db`; it reads `$FLEET_HOME/live`. Ctrl-C stops it.

## The burner

```sh
setsid nohup python3 -u fleet.py burn --pool 4 --forever > ~/burn.log 2>&1 </dev/null &
```

`~/burn.log` is the burner's live log: everything `burn` prints while it runs (claims, verdicts, the "falling back" and "back, resuming" lines, bench notices) lands there.

## Provider selection and review

`fleet.py` reads the worker pool from `config/workers.json` beside `fleet.py`, or from `$FLEET_CONFIG` when that is set. Each entry in the `workers` list:

| key | meaning |
| --- | --- |
| `name` | provider name used in logs, receipts, `usage.json`, and `limit.<name>.flag` |
| `enabled` | default true; false removes the provider from the pool |
| `drain` | spend this provider first (its quota expires soonest) |
| `fallback` | picked only when every drain provider in the pool is benched |
| `weight` | fair-use weight, default 1.0 (0 becomes 1.0); picks minimize calls per weight |
| `worker` | worker adapter path, relative to `fleet.py` unless absolute |
| `review` | review adapter path; defaults to `worker` |
| `roles` | optional list drawn from `work` and `review`; `["review"]` marks a review-only provider (claude): it names a `review` adapter, has no `worker` one, and never takes work |
| `bin` | CLI binary `preflight.py` checks on PATH (`bin` or `cmd`, else `name`) |
| `auth_check` | optional argv list (a non-empty list of non-empty strings) run before each launch; exit 0 means the CLI is signed in (see "Sign-in check") |
| `reset` | object with `type` (`rolling`, `credits`, or `plan`), `window_hours`, `est_calls`, `note`; `window_hours` is required for `rolling`, and `window_hours`/`est_calls` must be positive |

`cmd` and `note` are also allowed. The top-level `claude` object (`claude.cmd`) is the critic's CLI, not a worker. In the shipped config, codex is `drain` with a 5-hour rolling window and `est_calls: 40`; vibe and antigravity are `fallback`; antigravity carries `auth_check: ["agy", "usage", "--json"]` (agy usage reports quota without a model turn) while vibe has no `auth_check`; claude is review-only (`roles: ["review"]`, `bin: claude`, `auth_check: ["claude", "--version"]`), so it reviews and never writes code. `config_validate.py` checks this file (see Tools).

Adapters are bash scripts, invoked with two arguments each:

- worker: `bash <worker.sh> <worktree> <prompt-file>`
- review: `bash <review.sh> <review-worktree> <review_input.json>`

The review worktree is a fresh worktree at the task's base with the candidate patch already applied, so the reviewer reads the whole repo in context. `review_input.json` holds `{task, acceptance, paths, base}` plus `acceptance_result` when the acceptance check passed (from `runner.py` also `changed_files`, and `first_failure` in the result when the check failed once). The reviewer prints one JSON verdict as its last line: `{"verdict":"pass"}` or `{"verdict":"reject","reason":"..."}`.

Pick order (`pick`): available means not benched and not excluded. Drain providers are picked first, then plain providers (neither drain nor fallback), then fallback providers, but the fallback tier is reachable only when every drain provider in the pool is benched. Within a tier the pick is the lowest `calls/weight` from `$FLEET_HOME/usage.json`. Cross-model review: a drain provider's output may be reviewed by any pick, including itself (except a writer-pinned task, which is never reviewed by its writer even when that writer is a drain provider); any other worker's output is reviewed by `pick(pool, exclude=[worker])`, never the same provider. When no reviewer is available the task is parked as `review_pending` with the patch kept. Fallback mode is persisted in `$FLEET_HOME/fallback_mode`, and each switch prints one line: `<drains> benched, falling back to <name>` on entry and `<name> back, resuming` when a drain provider is picked again.

Writer pin: a batch line's `writer` (stored in the task's `writer` column, NULL or empty meaning unpinned) makes the task a single-provider task. A queued pinned task is only ever leased to its writer: the writer is resolved directly from the pool by name, bypassing the drain/fallback tiers, and the pick is not tracked in `fallback_mode` (a pinned fallback provider never prints the falling-back line). When the writer is benched (any `limit.<name>.flag` source) or no longer in the pool, the task simply stays `queued` with `revisions` unchanged while other tasks keep being picked; it is never handed to another provider, and it does not consume a `run --once` ahead of a runnable task. Only the `queued` status is gated this way: a pinned task in `review_pending` stays claimable for review even when its writer is benched or gone. The reviewer of a pinned task is never its writer, even when the writer is a drain provider (this overrides the drain self-review rule above for pinned tasks only); any other enabled, non-limited provider may review it, fallback providers included even while a drain provider is unbenched, so a drain-pinned task does not sit in `review_pending` forever. If no other provider can review, the task waits in `review_pending` as usual.

Single-adapter override: when `ORCH_WORKER_CMD` is set, the pool is one provider named `single` (drain, may review its own work) whose worker is `ORCH_WORKER_CMD` and whose review is `ORCH_REVIEW_CMD` or `ORCH_WORKER_CMD`. `ORCH_REVIEW_CMD` only takes effect together with `ORCH_WORKER_CMD`; without `ORCH_WORKER_CMD` the config file decides and `ORCH_REVIEW_CMD` is ignored.

## Usage limits and benching

A failed worker or review run whose output matches the usage-limit patterns benches the provider until 60 seconds after the printed reset time identified by `parse_reset`. If no reset time can be parsed, the provider is benched for `FLEET_COOLDOWN` seconds (default 1200). Fleet stores the `until` timestamp in `$FLEET_HOME/limit.<name>.flag`, records the limit in the budget ledger, and prints the bench deadline. For legacy flags, Fleet uses the flag's modification time plus `FLEET_COOLDOWN`. A worker-side limit requeues the task, and a review-side limit parks it as `review_pending`. Each `burn` pass retries providers that are available again, sleeping `--cooldown` between passes.

## Sign-in check

A worker entry may carry `auth_check`, the argv of a command that exits 0 when that CLI is signed in (for example `["agy", "usage", "--json"]`). Before launching a provider, `fleet.py` runs `preflight.check_auth` for it: before a worker's worktree is created (after the capacity gate) and before a task is set to `reviewing` for a reviewer (after the capacity gate). Within one process, a result of ok is reused for `FLEET_AUTH_TTL` seconds (default 600; 0 checks before every launch), so a signed-in provider is not re-checked on every task. A provider without `auth_check` is never checked, and the single-adapter override (`ORCH_WORKER_CMD`) has none.

The check runs non-interactively (stdin from `/dev/null`, no terminal, its own process group, cwd a temporary directory) with stdout and stderr discarded, so it can never leak the signed-in account into a result, log, or print. A command that exits nonzero, or cannot be started, means signed out: the provider is not launched; it is benched through the same `limit.<name>.flag` and never-shorter rule as a usage limit, with source `signed-out`, for `FLEET_AUTH_BENCH` seconds (default 1800), and `fleet.py` prints `<provider> benched until <HH:MM> (signed out: <reason>)`. The task goes back where it came from with `revisions` unchanged and no lesson: `queued` for a worker, `review_pending` with the candidate kept for a reviewer. A signed-out bench is not a usage limit: nothing is recorded in the budget ledger's `limits` table, and `_limited` honors a `signed-out` flag like the other sources, so the provider stays off until the bench ends. A check that runs past `FLEET_AUTH_TIMEOUT` seconds is killed with its whole process group and reported as unknown, not signed out: it never blocks a launch and is not cached.

## Provider outages (the breaker)

A provider that fails without producing anything is a provider problem, not bad work. A provider failure is a worker or review adapter run that exited nonzero and is not a usage limit, not exit 86 (wrong model), and not a run `fleet.py` itself killed at its work limit, and that left nothing usable: for a worker the captured patch is empty, for a review `parse_verdict` found no verdict.

A worker-side provider failure requeues the task with `revisions` unchanged, records no lesson, and runs no review. A review-side provider failure keeps the candidate and parks the task back as `review_pending`, recording the attempt's verdict as `{"verdict": "provider_failure", "reason": "<provider> exit <code>: <last non-empty stderr line, redacted, at most 200 chars>"}`. Such attempts do not count toward the 3 unusable reviews that escalate a task (`review unusable Nx`); only the other review attempts do. Counting worker and review attempts together from `fleet.db` (so the count survives restarts), a task escalates instead after its third provider failure: status `escalated`, `revisions` unchanged, no lesson.

Each provider also keeps a count of consecutive provider failures in `$FLEET_HOME/breaker.json`, a JSON object mapping provider name to that count, written atomically under a lock because pool mode runs threads. A worker run that exits 0, or a review run whose verdict parsed, resets its provider's count to 0; usage limits, wrong-model runs and timeouts leave it unchanged. When the count reaches `FLEET_BREAKER_THRESHOLD` (default 3; a missing, invalid or < 1 value means 3), the provider is benched through the same `limit.<name>.flag` and never-shorter rule as a usage limit, with source `outage`, for `FLEET_OUTAGE_BENCH` seconds (default 1800; invalid or < 1 means 1800), the count resets to 0, and `fleet.py` prints `<provider> benched until <HH:MM> (outage: <n> failures in a row)`. An outage bench is not a usage limit: nothing is recorded in the budget ledger's `limits` table for it.

## Guardrails: config/exclusions.json

`guardrails.py` loads `config/exclusions.json` (or `$FLEET_EXCLUSIONS` when set), which has three keys: `paths` (absolute or `~/...` entries, matched after realpath expansion by commonpath), `processes` (fnmatch patterns, and the check fails closed: if the config cannot be loaded, every process name counts as excluded), and `placeholders` (a list of `{label, path, note}` objects, e.g. the protected Mac work folder and the protected Mac VM, with paths marked `REPLACE_ME`). If the config is missing or invalid, path checks fail closed as well.

`fleet.py` enforces the exclusions on its own at three points: at `submit`/`submit-batch` (the repo path; an excluded repo exits 1 before anything is written), at launch (the repo and the new worktree; an excluded path escalates the task and no worker is started), and on the patch (every changed path; an excluded path escalates the task before any review runs). Each escalation also records a lesson (see Project memory).

## Project memory

The project of a task is the basename of its repo path. `memory/<project>/brief.md` is written by you and committed (an empty template is created on first access if missing); `memory/<project>/lessons.md` is append-only and git-ignored (`memory/*/lessons.md` in `.gitignore`). `fleet.py` prepends `memory.context_for(project)` (the brief plus the newest lessons that fit a 4000-byte budget) to every worker prompt, and appends `<task_id>: <reason>` to `lessons.md` on every rejection and escalation. The memory root defaults to `memory/` beside `fleet.py`; `FLEET_MEMORY_DIR` overrides it. A memory failure only prints a warning; it never changes a task's outcome.

## Acceptance check before any reviewer

When a task has an `--acceptance` command, `fleet.py` runs it in the review worktree with the candidate applied (`bash -c <acceptance>`, `GIT_*` variables stripped from the environment, `work_limit` seconds timeout) before launching any reviewer adapter. A failure or timeout is a reject verdict flagged `acceptance_failed`: no reviewer runs, and nothing is recorded in the usage or budget ledgers. On success the output tail is added to `review_input.json` as `acceptance_result`.

## Verdicts and task lifecycle

Task status flows `queued -> running -> reviewing -> ready | rejected | escalated`, plus `review_pending` when parked for lack of a reviewer. Review verdicts: `pass` makes the task `ready`; `reject` requeues the task on the first rejection (`revisions=1`, reason stored in `last_feedback`, and the next worker prompt is a REVISION prompt containing the feedback and the previous diff) and escalates it on the second; an unparseable or timed-out review (`retry`) triggers a re-review, escalated after 3; `limit` benches the reviewer and parks the task as `review_pending`. A review attempt whose adapter exited nonzero without a parseable verdict is a `provider_failure`, not a `retry`: the candidate is kept and the task returns to `review_pending` (see "Provider outages (the breaker)"). A worker that produces no changes is `rejected`; a patch that does not reproduce its recorded tree is `escalated`.

## Budget ledger

`$FLEET_HOME/budget.db` (SQLite) is written by `fleet.py` after every worker and review run (table `usage`: worker, kind, seconds, ts) and after every usage limit (table `limits`: worker, ts). Acceptance-check runs are not recorded. `budget.py` reports on the ledger:

```sh
python3 budget.py
python3 budget.py calibrate
```

Plain `python3 budget.py` prints, per worker, the rolling-window `calls`/`seconds` (`window_usage`) and the `would_waste` estimate (estimated calls minus calls used in the current window; `wasting` is true when calls would reset unused within 2 hours). `budget.py calibrate` prints each rolling worker's `est_calls` and its source: `limits` (median of the last 3 limit samples), `observed` (busiest window), or `config`. `budget.py` has no `--help`: any first argument other than `calibrate` runs the report, and `window_usage` creates `budget.db` if it is missing. In the library, `budget.would_waste` and `budget.estimate_calls` open `budget.db` read-only and never create it, while `budget.record` and `budget.record_limit` create it. `budget.propose_backlog_burn` suggests queued tasks to run before a window resets.

## Clean shutdown on SIGTERM

During `run` and `burn`, SIGTERM and SIGINT are caught: every child process group receives SIGTERM and a shutdown flag is set. The flag is checked at safe points between steps, and the process then exits with 128+signum. An interrupted attempt intentionally skips writing `exit.json`, so `reconcile` treats it as `ambiguous` and its worktree is dropped; the task goes back to `queued` or `review_pending`, or `escalated` after 2 ambiguous attempts. `requeue` clears that interrupted count (`ambiguous` becomes `ambiguous_cleared`).

## Tools

```sh
python3 metrics.py
python3 metrics.py --db /path/to/fleet.db --since-hours 24 --attempts /path/to/attempts
python3 gc.py
python3 gc.py 30 --verbose
python3 gc.py --worktrees --apply
python3 gc.py --dry-run --home /path/to/fleet-home
python3 status_page.py
python3 status_page.py /var/www/fleet_status.html
python3 config_validate.py
python3 preflight.py codex /path/to/repo main
```

- `metrics.py [--db PATH] [--since-hours H] [--attempts DIR]` prints per-kind and per-provider burn stats (count, timed, total/avg seconds, pass/reject/rate) from the `attempts` table and the attempt start receipts. It opens the database with `mode=ro` and exits 1 when there is no database.
- `gc.py [DAYS] [--worktrees] [--apply | --dry-run] [--verbose] [--home PATH]` prunes old attempt directories under `$FLEET_HOME/attempts` (default 7 days; the cutoff is held at least one work-limit back from now, so a shrinking DAYS cannot reach a live attempt). It is a dry run by default and only prints what would go; `--apply` deletes. `--worktrees` switches to stale worktrees and removes only `fleet-wt-*` worktrees that git lists in the receipt's task repo and that are named as the checkout in this fleet's own `start.json` receipts, so a sibling worktree such as another fleet's engine is never touched; the main worktree is always kept. The controller database is opened read-only, and pruning is refused when the patches table cannot be read.
- `status_page.py [output]` renders a static HTML snapshot of `fleet.db` plus the budget panel to `output` (default `./fleet_status.html`). It writes that HTML file (atomically) and refuses an output path pointing at the fleet or budget database.
- `budget.py` and `budget.py calibrate`: see "Budget ledger".
- `config_validate.py` takes no arguments and ignores `--help`. It validates `config/workers.json` and `config/exclusions.json`: required keys and types, the drain+fallback conflict, duplicate names, worker/review files must exist relative to the repo root, positive weight/`window_hours`/`est_calls`, reset types, a review-only entry (`roles: ["review"]`) needing a `review` adapter and no `worker` one, absolute or `~/` exclusion paths, and the placeholder shape. Exit 0 when clean, 1 with the problems on stderr.
- `preflight.py <worker> <repo> <base>` takes three positional arguments. It checks that the worker's CLI binary (`bin` or `cmd` from the registry, else the worker name) resolves on PATH, that the host architecture is x86_64 or aarch64 (amd64/x64/arm64 aliases), and that `<base>` is a commit in `<repo>` (offline git calls only). It prints a JSON report; exit 0 pass, 1 fail, 2 bad arguments. Its library also has `check_auth(entry)`, which runs a worker entry's `auth_check` argv non-interactively and reports signed in / signed out / unknown (see "Sign-in check").
- `guardrails.py` is the library behind the exclusion checks (`is_excluded_path`, `assert_allowed`, `is_excluded_process`). Run directly, it prints excluded/allowed for a few sample paths. It ignores `--help`.
- `memory.py` is the library behind project memory (`context_for`, `get_brief`, `read_all`, `append_lesson`). Run directly, it demos against a temporary directory. It ignores `--help`.
- `events.py` is an append-only JSON Lines event log at `$FLEET_HOME/events.jsonl` (`emit(kind, **fields)` to append, `read_since(ts)` to read). Run directly, it demos against a temporary directory. It ignores `--help`.

## Environment variables

| variable | effect |
| --- | --- |
| `FLEET_HOME` | State directory (default `~/.fleet`): `fleet.db`, `attempts/`, `live/`, `usage.json`, `limit.<name>.flag`, `breaker.json`, `fallback_mode`, `export/`, `events.jsonl`, `budget.db`. |
| `FLEET_CONFIG` | `workers.json` to read instead of `config/workers.json` beside `fleet.py`. |
| `ORCH_WORKER_CMD` | Single-adapter override: one `single` provider using this worker script (see "Provider selection and review"). |
| `ORCH_REVIEW_CMD` | Review script for that single provider; only takes effect together with `ORCH_WORKER_CMD`. |
| `FLEET_COOLDOWN` | Seconds since `limit.<name>.flag` was written during which a provider stays benched after a usage limit (default 1200). Also the default for `burn --cooldown`. |
| `FLEET_BREAKER_THRESHOLD` | Consecutive provider failures counted in `breaker.json` after which a provider is benched for an outage (default 3; missing, invalid or < 1 means 3). |
| `FLEET_OUTAGE_BENCH` | Seconds an outage bench (`limit.<name>.flag` with source `outage`) lasts (default 1800; invalid or < 1 means 1800). |
| `FLEET_AUTH_TIMEOUT` | Seconds an `auth_check` command may run before it is killed with its process group; a timeout means unknown, not signed out, and never blocks a launch (default 30; invalid or < 1 means 30). |
| `FLEET_AUTH_TTL` | Seconds within one process that a signed-in (ok) auth check is reused before the next launch (default 600; 0 checks before every launch; invalid or < 0 means 600). |
| `FLEET_AUTH_BENCH` | Seconds a signed-out provider is benched (`limit.<name>.flag` with source `signed-out`) (default 1800; invalid or < 1 means 1800). |
| `FLEET_EXCLUSIONS` | `exclusions.json` to read instead of `config/exclusions.json` beside `fleet.py`. |
| `FLEET_MEMORY_DIR` | Memory root instead of `memory/` beside `fleet.py`. |
| `FLEET_TUI_IMAGES` | `0` forces the coloured provider text tags in `fleet tui` (no `textual-image` logos), for terminals without kitty/iTerm2 graphics or for tests. |
| `FLEET_TUI_CACHE_DIR` | Directory for the `fleet tui` snapshot cache instead of `~/.cache/fleet-tui` (default `~/.cache/fleet-tui`; wipe with `rm -rf ~/.cache/fleet-tui`). |
| `FLEET_COCKPIT_URL` | Cockpit server base URL for the `c` conversations in `fleet tui`; overrides the `cockpit_url` key in `~/.fleet-client/config.json`. |
| `FLEET_COCKPIT_TOKEN` | Token file for the cockpit; overrides `cockpit_token_file` (which defaults to the regular `token_file`). |

## Which commands write state

Only these write: `fleet.py submit`, `submit-batch`, `requeue`, `reconcile`, `run`, and `burn` write `fleet.db`; `fleet.py export` writes its output files; `status_page.py` writes its HTML file; `budget record` and `budget record_limit` write `budget.db` (and a plain `python3 budget.py` run creates it via `window_usage`). `fleet.py status` and `export` also create `fleet.db` (and migrate its schema) when it is missing or old. `fleet.py watch` does not open `fleet.db`; it reads `$FLEET_HOME/live` and creates that directory if missing. When you only want to inspect a CLI's options, use `--help` on `fleet.py`, `gc.py`, `metrics.py`, or `status_page.py`; the other scripts treat `--help` as an ordinary argument.
