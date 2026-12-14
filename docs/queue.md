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

## 2. A review is bounded in what it reads and in tokens/time

The review adapters (`workers/vibe_review.sh`, `workers/codex_review.sh`,
`workers/antigravity_review.sh`, `workers/stub_review.sh`) share the same
contract:

- the prompt states the touched paths (the task's `paths`, whitespace
  collapsed, at most 40) as what the change is **expected** to touch, not a
  prohibition: an edit outside them is allowed but must be justified by the
  task, and is grounds for a reject only when it is unrelated to the task. The
  reviewer may read the diff, the declared files and the files they touch, and
  their callers and tests, only as far as needed to decide — then stop; plus,
  when a touched file is a module, its own test file. No repo-wide
  exploration.
- a hard token cap and a tighter time cap, both overridable by env, in this
  order: `ORCH_REVIEW_TIMELIMIT` -> `ORCH_VIBE_TIMELIMIT` -> `ORCH_WORK_LIMIT`
  capped at 600 -> **600 s** (for review leases the runner sets
  `ORCH_REVIEW_TIMELIMIT` to `min(work_limit, 600)` — never above the lease's
  work limit, at most 600 s — unless the operator already set
  `ORCH_REVIEW_TIMELIMIT` / `ORCH_VIBE_TIMELIMIT`, which still wins; so a
  review with no env var set at all is capped at 600 s).
  `ORCH_REVIEW_MAXTOKENS`, when set, wins outright (no scaling). Otherwise the
  token cap scales with the patch under review: every adapter computes it
  through one shared helper in `workers/_scrub.sh` from the changed lines
  (insertions + deletions) in the diff the adapter builds, `git diff <base>`
  in the review worktree — `budget = min(600000, max(120000, 240 * lines))`,
  so 500 lines -> 120000, 1000 -> 240000, 2000 -> 480000, 2500+ -> 600000.
  Every adapter calls the model through the `run_worker` wrapper from
  `workers/_scrub.sh`
  (env scrubbing included); `timeout` may only ever wrap that wrapper, never
  the bare CLI. `vibe` receives the caps as real flags (`--max-tokens`,
  `--time-limit`); `agy` takes the time cap as `--print-timeout`; `codex` has
  no cap flags of its own, so its time cap is a hard `timeout` around the
  wrapper and its token budget is enforced by trimming the diff handed to the
  reviewer (`git diff <base> | head -c`, about 4 chars per token).
- if the model hits the token cap, the adapter prints one line on stderr
  naming both numbers — `review: stopped at token cap 480000 (patch 2000 lines)`
  — and the runner records a `token_limit` reason (a retry verdict) carrying
  that same line instead of an empty one, so the next operator can tell a big
  patch from a looping reviewer. The provider is *not*
  benched for this; it is our own cap, not a usage limit.

The cap is review-only: the writer adapters (`workers/vibe.sh`,
`workers/antigravity.sh`) still take `ORCH_WORK_LIMIT` as-is (default 1400 s),
with their own explicit `ORCH_VIBE_TIMELIMIT` / `ORCH_AGY_TIMEOUT` winning.

Each adapter keeps its output contract: one JSON verdict line on stdout.
