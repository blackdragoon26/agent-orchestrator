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
worktree, an arch mismatch can make that acceptance meaningless (a textual suite
silently skips without the pinned venv, so it "passes"). So when the
reviewer's arch differs from the pin, the mismatch is recorded instead of
filtering the candidate out:

- the review attempt row and the lease dict gain `arch_mismatch: true` and
  `require_arch: "<pin>"` (`false` / `null` when they match);
- `review_input.json` carries `"arch_pin": {"require_arch": ..., "runner_arch":
  ...}` (absent when they match), and the reviewer prompt gets one line: the
  acceptance result was produced on `<runner_arch>` for a task pinned to
  `<require_arch>`, so a pass is not evidence about that arch — judge by reading
  and say so in the verdict;
- the task view (`GET /v1/tasks/{id}`, `fleet status`) only gains keys on the
  review attempt; existing keys are unchanged.

## 2. A review is bounded in what it reads and in tokens/time

The review adapters (`workers/vibe_review.sh`, `workers/codex_review.sh`,
`workers/antigravity_review.sh`, `workers/stub_review.sh`) share the same
contract:

- the prompt states the touched paths (the task's `paths`, whitespace
  collapsed, at most 40) and instructs the reviewer to read **the diff and
  those files only** — plus, when a touched file is a module, its own test
  file — and to stop reading once it can decide. No repo-wide exploration.
- a hard token cap and a tighter time cap, both overridable by env, in this
  order: `ORCH_REVIEW_TIMELIMIT` -> `ORCH_VIBE_TIMELIMIT` -> `ORCH_WORK_LIMIT`
  capped at 600 -> **600 s** (for review leases the runner sets
  `ORCH_REVIEW_TIMELIMIT` to `min(work_limit, 600)` — never above the lease's
  work limit, at most 600 s — unless the operator already set
  `ORCH_REVIEW_TIMELIMIT` / `ORCH_VIBE_TIMELIMIT`, which still wins; so a
  review with no env var set at all is capped at 600 s).
  `ORCH_REVIEW_MAXTOKENS` defaults to 120000. Every adapter
  calls the model through the `run_worker` wrapper from `workers/_scrub.sh`
  (env scrubbing included); `timeout` may only ever wrap that wrapper, never
  the bare CLI. `vibe` receives the caps as real flags (`--max-tokens`,
  `--time-limit`); `agy` takes the time cap as `--print-timeout`; `codex` has
  no cap flags of its own, so its time cap is a hard `timeout` around the
  wrapper and its token budget is enforced by trimming the diff handed to the
  reviewer (`git diff <base> | head -c`, about 4 chars per token).
- if the model hits the token cap, the adapter prints one line on stderr —
  `review: stopped at token cap` — and the runner records a `token_limit`
  reason (a retry verdict) instead of an empty one. The provider is *not*
  benched for this; it is our own cap, not a usage limit.

The cap is review-only: the writer adapters (`workers/vibe.sh`,
`workers/antigravity.sh`) still take `ORCH_WORK_LIMIT` as-is (default 1400 s),
with their own explicit `ORCH_VIBE_TIMELIMIT` / `ORCH_AGY_TIMEOUT` winning.

Each adapter keeps its output contract: one JSON verdict line on stdout.
