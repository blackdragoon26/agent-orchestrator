# Shared queue: review path

Two properties of the review path, both enforced in `queue_store.lease_review`
and `runner.py`:

## 1. A review never inherits the writer's arch pin

A task's `require_arch` / `require_tags` pin **where the task may be written**
(the work lease still only goes to a matching arch). They never block a
**review** lease: any runner with the `review` role can review, subject to the
standing rules (never the runner that wrote the latest patch, provider /
self-review rules, project review roles, benches, health, paused; a runner's
own `opt_in_tags` floor still applies).

Because the reviewer runs the task's acceptance command inside the review
worktree, a pin mismatch can make that acceptance meaningless (a textual suite
silently skips without the pinned venv, so it "passes"; an amd64-only suite
fails on arm64 for a correct patch). So when the reviewer does not satisfy the
pin, the mismatch is recorded instead of filtering the candidate out:

- the review attempt row and the lease dict gain `arch_mismatch: true` and
  `require_arch: "<pin>"` (`false` / `null` when they match), and
  `tags_mismatch: true` with `require_tags: [...]` when the reviewer's tags do
  not cover the task's `require_tags` (`false` / `null` when they cover them);
- `review_input.json` carries `"arch_pin": {"require_arch": ..., "runner_arch":
  ...}` (absent when they match) and/or `"tags_pin": {"require_tags": [...],
  "runner_tags": [...]}` (absent when covered), plus
  `"acceptance_inconclusive": true` and `"acceptance_inconclusive_reason":
  "arch_mismatch" | "tags_mismatch" whenever the pin is mismatched, and the
  reviewer prompt gets one line per mismatch: the acceptance result was produced
  on `<runner_arch>` / on a runner with tags `[...]` for a task pinned to
  `<require_arch>` / requiring tags `[...]`, so a pass is not evidence about the
  pin and a local failure is not a reject here — judge by reading and say so in
  the verdict;
- **a local acceptance failure is only an automatic reject when the reviewer
  satisfies the pin.** On a pin mismatch the acceptance still runs and its
  output (code, reason, tail) still goes to the reviewer in
  `review_input.json`, but the failure is marked inconclusive and the reviewer
  adapter decides from the diff. A matching reviewer keeps the old behaviour
  exactly: acceptance failure is a reject with no reviewer involved. If the
  reviewer also cannot decide it escalates, and the task ends up `escalated`
  for a human — never silently `rejected`, never left in `review_pending`
  without an attempt recorded;
- the stored verdict of a pin-mismatched review attempt is marked
  `"acceptance_inconclusive": true` with `"acceptance_inconclusive_reason":
  "arch_mismatch" | "tags_mismatch"` in addition to `verdict`/`reason`;
- the task view (`GET /v1/tasks/{id}`, `fleet status`) only gains keys on the
  review attempt; existing keys are unchanged.

## 2. A review is bounded in what it reads, and in one hidden guard

The review adapters (`workers/vibe_review.sh`, `workers/codex_review.sh`,
`workers/antigravity_review.sh`, `workers/claude_review.sh`,
`workers/stub_review.sh`) share the same prompt, built once in
`workers/_review_prompt.sh`, and the same contract:

- the prompt states the touched paths (the task's `paths`, whitespace
  collapsed, at most 40) as what the change is **expected** to touch, not a
  prohibition: an edit outside them is allowed but must be justified by the
  task, and is grounds for a reject only when it is unrelated to the task. The
  reviewer reads the change to every changed file completely, tests too, and
  says which part it did not read. Around that it may read the files they touch
  and their callers and tests, only as far as needed to decide. No repo-wide
  exploration.
- one hidden runaway guard bounds every worker and review run, however many
  model chunks it takes: `ORCH_RUNAWAY_TOKENS` (default **2000000** tokens) and
  `ORCH_RUNAWAY_SECONDS` (default **1800 s**). There is no small per-review
  token cap (the old `min(600000, max(120000, 240 * changed lines))` scale is
  gone) and no 600 s review cap: for a review lease the runner sets
  `ORCH_REVIEW_TIMELIMIT` to `max(ORCH_RUNAWAY_SECONDS, work_limit - 60)`, and
  an explicit operator `ORCH_REVIEW_TIMELIMIT` / `ORCH_VIBE_TIMELIMIT` still
  wins. An explicitly set `ORCH_RUNAWAY_SECONDS` is honoured as is (a bigger
  `work_limit` never raises it back), and the runner's own review watchdog runs
  `120 s` above that timelimit, so the adapter's `--time-limit` plus
  `_vibe_loop.py`'s 60 s grace and its plain-words guard line always land first:
  an 1800 s review is never killed at 600 s. `workers/_scrub.sh`'s `time_limit`
  follows the lease's `ORCH_WORK_LIMIT` in both directions (a 2400 s lease is
  never clamped back to 1800 s), else the guard's seconds.
- `workers/_vibe_loop.py` drives both Vibe adapters (`workers/vibe.sh`,
  `workers/vibe_review.sh`). The first chunk starts a session
  (`--session-id <uuid>`) in a fresh `0700 --output-dir` and runs the prompt
  with what is left of the guard as `--max-tokens` / `--time-limit`; a chunk
  that stops on a limit (vibe exit 3, or an `export.json` outcome of
  `turn_limit` / `token_limit` / `length` / `deadline`) is continued silently
  with `vibe --resume <uuid> -p "continue"` and the remaining budget; the
  resumed chunk keeps `--trust` / `--auto-approve` (the CLI applies
  `--auto-approve` to a resumed session) and carries what is left of
  `--max-price`, which is cumulative. A `price_limit` stop is never continued:
  the run ends with `stopped at the price cap (--max-price X)`. Three
  consecutive chunks that spend nothing stop the loop. Small `--max-turns` /
  `--max-tokens` values never reach vibe from a worker or a review. Chunk
  stdout/stderr are inherited, not buffered, so output streams live and a kill
  keeps the tail; `SIGTERM`/`SIGINT` on the loop kill the active chunk's
  process group (its own session) and remove the temp `vibe-chunks-*`
  directory, so no orphaned `vibe` edits the worktree after a cancel.
- when the guard trips, the adapter stops with one plain-words line on stderr
  — `stopped at runaway safety guard (2000000 tokens / 1800s)`, or
  `stopped after 3 chunks with no progress` — and the runner records a
  `runaway_guard` reason (a retry verdict) carrying that line instead of an
  empty one. The provider is *not* benched for this: it is our own guard, not
  a usage limit, and a normal multi-chunk completion ends with the last
  chunk's verdict, never a retry.
- every adapter calls the model through the `run_worker` / `run_vibe` wrapper
  from `workers/_scrub.sh` (env scrubbing included); `timeout` may only ever
  wrap that wrapper, never the bare CLI. `vibe` receives the remaining guard
  as real flags (`--max-tokens`, `--time-limit`); `agy` takes the guard's wall
  clock as `--print-timeout`; `codex` has no time or token flag of its own, so
  its wall clock is a hard `timeout` around the wrapper. No adapter trims the
  diff handed to the reviewer to a token budget.

The guard is the same for writers and reviewers: `workers/vibe.sh`,
`workers/antigravity.sh` and `workers/codex.sh` use the guard's seconds too
(explicit `ORCH_VIBE_TIMELIMIT` / `ORCH_AGY_TIMEOUT` / `ORCH_CODEX_TIMEOUT`
still win), never the old 1400 s worker default.

Each adapter keeps its output contract: one JSON verdict line on stdout.

`workers/claude_review.sh` runs Claude Code as the **critic only**: `claude -p`
with `Read`, `Grep`, `Glob` and the read-only git commands allowed, every edit,
write, commit and push denied, and `--permission-prompts none` so a prompt can
never hang a headless run. There is no `claude` worker adapter, so Claude is
never used to write code. The registry marks it `roles: ["review"]`, and a
runner advertises `claude` only when the binary is actually installed on that
machine — `vivobook` reviews with Claude while `worker1` and `oracle-main`
never claim a review they cannot run.

## 3. Which provider writes a task, and the Mistral fallback

A task may carry an `ai` attachment — the `worker` and `critic` triples the
cockpit's AI settings resolved at submit time (`docs/cockpit.md`), stored on
the task and validated on the way in (`POST /v1/tasks` answers 400 on anything
malformed). The lease then hands the runner the exact role:

- the worker lease goes to a runner advertising that provider for **work**;
  when the named provider is benched, out of quota or advertised by no online
  runner, the task runs on `vibe` / `mistral-large-4-0` with a plain-words
  `fallback_note` recorded on the task and the attempt instead of waiting
  forever — and when another online runner does advertise it, the task is left
  for that runner rather than stolen;
- the same rule places the review on the named critic. A critic pinned to
  another provider may only be reviewed by that provider or by the Mistral
  fallback -- never by an unrelated one, whose adapter would be handed another
  provider's model. A critic that cannot take it here (benched, signed out, or
  the writer's own provider and model without self-review) falls back to
  Mistral with the note.

  The self-review rule is about the model, not just the provider: a *different*
  model on the writer's own provider is an independent reviewer, which is what
  keeps the shipped `worker=vibe/deepseek-v4-1-flash-1017` +
  `critic=claude/sonnet` defaults working when Claude is offline -- the review
  runs on `vibe/mistral-large-4-0` with the note instead of stalling in
  `review_pending`. A task the operator pinned to the very model that wrote the
  patch is still reviewed by it (self-review recorded on the attempt) rather
  than left in the queue for ever. A task that fell back as a worker and again
  as a critic keeps **both** notes.

Work and review capability are separate lists on the runner (`providers` for
work, `review_providers` when it differs), so a critic-only provider never
makes a machine claim work. `POST /v1/lease` records the runner's **union** of
both lists, whichever half it ends up leasing from, so an idle work poll never
erases a review-only provider (claude) from what the machine advertises. Only
paused and unhealthy runners count as online when the queue decides whether
another machine will take a task, so a paused or sick runner cannot make the
queue wait for it.

Each adapter receives the role as `ORCH_MODEL` (`--model`) and `ORCH_EFFORT`
(`--thinking` for Vibe, `--effort` for agy and claude), so a task pinned to
DeepSeek runs through the operator's own Vibe plan with no separate key. The
Gemini models carry their effort in the model name, so `agy` is only handed
`--effort` for a model that takes one (`workers/_agy_effort.sh`;
`ORCH_EFFORT_FLAG=0|1` forces it off or on).
