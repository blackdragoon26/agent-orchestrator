# agent-orchestrator — design (v4)

A personal, loosely coupled system where cheaper worker AIs do real
engineering work across Sankalp's machines, every worker's idle quota gets
spent on real backlog so none rots unused, and output is reviewed and
non-slop. Sankalp stays in the loop and applies/pushes everything himself.
This is an efficiency tool, not full autonomy.

## What changed from v2 (after a Codex critique pass)
The Boss is no longer the live orchestrator. A non-AI **Controller** (plain
software + a durable queue) owns execution state, dispatch, accounting, and
recovery. The Boss only plans. This removes the single biggest flaw: an
expensive, flaky LLM session being the thing the whole fleet depends on to
recover. Work already launched can finish and record its result while Claude
is unavailable.

## Cast
- **You (Sankalp).** Set goals and preferences. Apply patches, commit, push,
  open PRs from a trusted checkout. Approve consequential scope changes.
  Final say.
- **Boss (Claude, planner).** Turns a request into a task with a pinned Git
  base, scope, acceptance criteria, and a work limit. Reads durable job
  records on demand. Resolves ambiguous failures, summarizes for you. Emits
  typed actions only (enqueue task, request review). Holds no transport or
  push creds. Writes no code.
- **Controller (plain software, no model in its path).** The spine. Persists
  jobs and attempts in SQLite, reserves estimated budget, matches
  capability, issues leases, records results, enforces review and retry
  rules. Survives restarts. Lives on oracle-main.
- **Runner + Worker (Codex / Gemini / Vibe).** The runner makes an isolated
  checkout and invokes a worker CLI through a thin adapter; the worker edits
  that checkout; the runner captures the patch, logs, and any usage. One
  adapter per worker. Adapters translate invoke / cancel / exit into one
  contract.
- **Reviewer (Judge, Claude, fresh context).** Inspects the exact patch
  against the task + check results. Returns pass, reject-with-findings, or
  escalate. Read-only. This is the gate.
- **Critic (optional, quota-funded).** A second adversarial opinion run on
  spare worker quota. May flag concerns but can NEVER override the gate. Off
  by default; used to spend idle quota, not as a quality gate.

Loop: you -> Boss plans task -> Controller reserves budget + leases a
(worker, runner) -> worker edits a disposable checkout -> runner returns a
patch bound to the base + tree ID -> Reviewer judges the patch -> pass =>
you apply + push | reject => one targeted revision, then escalate.

## Artifact flow (how work becomes a commit)
Persist base commit, the complete patch (added files included), the
resulting tree ID, and the check results. Bind the verdict to that artifact.
If the integrated contents change (e.g. after a rebase), re-review. The
worker's modified checkout is disposable. You apply the patch on the pinned
base in a trusted checkout, verify the tree, commit, push, open the PR.

## Security model
- Models get typed task actions, not a shell. The Boss cannot run arbitrary
  poolctl / SSH or read inherited creds.
- Transport creds live inside the Controller's boundary; provider creds
  scoped to their CLI; GitHub write creds only in your environment.
- Worker code and repo checks run in an isolated workspace with limits on
  filesystem, network, and resources. A repo file or issue must not be able
  to steer a model into an unrelated action.

## Reliability (cross-machine)
- Every attempt has an ID and a launch receipt persisted on the runner.
- Reconcile uncertain outcomes through poolctl before retrying; accept
  results only from the current attempt; a blind retry must not spend quota
  twice or merge a stale patch.
- Reconciliation marks worker and review launches without an exit receipt
  `ambiguous` and counts them per task, including attempts marked in the same
  pass. Below two interruptions, the task returns to `review_pending` with an
  intact candidate patch or to `queued` otherwise. At two or more interruptions,
  reconciliation records the reason, escalates the task, and stops automatic
  retries.
- A lease can expire while the process still runs; record cancellation as
  confirmed only when the runner verifies exit.

## Capability matching
Match on a recent preflight: CLI version, architecture, noninteractive auth,
workspace capacity, availability. A missing/!auth CLI is a placement
failure, not a worker-quality signal. Preflight runs runner-side before each
launch.

## Budget + fair use
- No provider exposes a live quota API, so track estimates per provider
  account and reset window. Reserve before starting, reconcile from reported
  usage where available. Count planning and review spend too.
- Pick a worker by capability first; use an approaching reset as a
  tie-breaker among suitable workers.
- Fair-use burn: when a window would reset with fuel left, surface it to
  Sankalp ("this window wastes X in Y hours, here is the real backlog I would
  spend it on") and get his yes before spending. Do not auto-spend. Never
  invent make-work. Idle when the backlog is empty. (Codex argued exhausting
  quota is busywork; true only if the work is invented. Real backlog spent
  early, with the human's ok, is not waste.)
- Ping Sankalp instead of auto-spending when Claude's own reset is at stake
  or a large amount is about to be wasted.

## Fallback providers
- A worker entry in `config/workers.json` may set `"fallback": true` (never
  together with `"drain": true`; `config_validate.py` rejects that combo).
  Fallback providers are the last resort: they run only when every drain
  provider in the pool is benched on a usage limit. A disabled provider is
  not in the pool at all, so it never blocks (or unblocks) the fallback tier.
- `pick(pool, exclude=())` tiers the available (not benched, not excluded)
  providers: drain first, then providers that are neither drain nor fallback,
  then fallback providers — but only when no drain provider in the pool is
  available. An available drain provider that is merely excluded from a pick
  still blocks the fallback tier (so a review never falls back to the worker
  it must not use). Within a tier the lowest calls-per-weight wins, as before.
- Review is cross-model except for drain workers: a drain worker's output may
  be reviewed by `pick(pool)` (self-review allowed); any other worker's output
  is reviewed only by `pick(pool, exclude=[worker])`, never by the same
  provider. If no other provider is available, the task is parked as
  `review_pending` with its candidate kept. On the re-review path the worker
  is the `provider` recorded in the `start.json` of the attempt that produced
  the latest candidate; if that is missing, any reviewer is allowed. A pass
  never reclaims a task it parked that way, so `fleet.py run` returns instead
  of spinning on `review_pending`.
- Fallback mode is persisted in `FLEET_HOME/fallback_mode`, so it survives
  restarts and separate `run --once` invocations. A worker pick that lands on
  a fallback provider prints `<drain names> benched, falling back to <name>`
  once and enters fallback mode; a worker pick that lands on a drain provider
  while in fallback mode prints `<name> back, resuming` once and leaves it.
  The transition is guarded by a lock (pool mode) and each line is printed once
  per switch, never on every pick.
- `FLEET_CONFIG` points `worker_pool()` at another workers.json (the tests use
  it to point at a fake registry; unset, it reads `config/workers.json` beside
  `fleet.py`). Adapter paths still resolve relative to `fleet.py`'s folder
  unless absolute, and `ORCH_WORKER_CMD` still overrides everything.

## Machines (4, plus a future phone)
- **Control plane: oracle-main (arm64, always-on).** Controller, durable
  state (SQLite), artifact storage, status UI via control.sankalpjha.dev
  (Clerk-gated). Reuse poolctl for machine comms.
- **Runners (always-on):** vivobook (amd64), oracle-main, oracle-worker-1
  (arm64).
- **Mac (arm64, on-demand only).** Opportunistic runner when in use; never
  always-on. Hard exclusions: the alternate-account Claude work, and the UTM
  VM running the facebook/bpfilter + HAMi pipeline. Never touched.
- **Phone:** out of scope.

## Loose coupling (hard requirement)
Add a worker = one adapter + one registry entry + a working CLI on an
eligible runner. Zero changes to the Controller lifecycle or the review
path. Same for runners: join by passing preflight.

## Per-project memory
Decided: a short human-editable brief plus lessons, as plain files in this
repo. Not agent-playbooks, not a DB.
- Layout: `memory/<project>/brief.md` and `memory/<project>/lessons.md`.
  `<project>` is the basename of the target repo's top-level directory. A
  project name must be a single path component (no `/`, no `..`, not empty);
  anything else is a `ValueError`, so a name can never escape `memory/`.
- `brief.md` is written by Sankalp: goals, conventions, things never to do.
  If missing, it is created from a fixed template with empty sections
  (`## Goals`, `## Conventions`, `## Never`). An existing brief is never
  overwritten by code.
- `lessons.md` is append-only, one line per lesson:
  `- <UTC ISO-8601 timestamp> <text>`. Newlines in the text are collapsed to
  spaces so one lesson is always one line. The Controller appends a lesson
  when a task is rejected or escalated (the reviewer's reason, prefixed by
  the task id).
- API (`memory.py`): `get_brief(project) -> str`,
  `append_lesson(project, text) -> None`, `read_all(project) -> str` (brief
  followed by lessons), `context_for(project, max_bytes=4000) -> str` (the
  brief plus the most recent lessons that fit, newest kept, for injection
  into worker prompts). Root defaults to `memory/` next to `fleet.py`,
  overridable with `FLEET_MEMORY_DIR`.
- Workers get `context_for(project)` prepended to their task. Reviewers do
  not; they judge the patch against the task alone.

## Guardrails / exclusions
Things the fleet must never touch, enforced in code, not by prompt.
- `config/exclusions.json`:
  `{"paths": [<path prefixes>], "processes": [<name patterns>],
  "placeholders": [<labelled entries not yet filled in>]}`.
  Paths may start with `~`, which expands to the current user's home.
- Seed paths (vivobook): `/mnt/backup`, `/etc`, `/boot`, `~/.ssh`,
  `~/.config/gh`, `~/Job`. Mac entries stay as clearly labelled
  placeholders (alternate-account Claude work, the UTM VM running the
  facebook/bpfilter + HAMi pipeline) until their real paths are filled in.
- Matching is by path component on the fully resolved path
  (`os.path.realpath`: `~` expanded, `..` and symlinks followed). `/etc`
  excludes `/etc` and `/etc/x`, but not `/etcetera`. A symlink inside a repo
  pointing into an excluded tree is excluded.
- Fail closed: if `exclusions.json` is missing, unreadable or invalid JSON,
  every path is treated as excluded and `assert_allowed` raises.
- API (`guardrails.py`): `load_exclusions(path=None) -> dict`,
  `is_excluded_path(path) -> bool`, `assert_allowed(path) -> None` (raises
  `PermissionError` naming the matching rule), `is_excluded_process(name)
  -> bool` (`fnmatch` patterns). Config path overridable with
  `FLEET_EXCLUSIONS`.
- The Controller checks: the target repo at submit, the worktree before
  launching a worker, and every file path in a produced patch (resolved
  against the worktree) before it can become `ready`.

## Phase 1 (minimal, proves the loop end to end on one machine)
Adapted to the real assets: use vivobook + Codex first, because Codex is
authed there and expiring, so it is the asset to drain.
- One machine (vivobook), one repo, one worker (Codex, proven noninteractive),
  one fresh Claude review per candidate, one active job. SQLite job state,
  artifacts on disk, local dispatch. Small status view behind the Clerk gate
  later.
1. You submit a small real task with an observable acceptance check and a
   pinned base commit.
2. Controller records the attempt + estimated spend before launch. Worker
   runs in a disposable checkout with a time limit. Capture the full patch;
   run checks in isolation.
3. Reviewer gets task + patch + check results. Persist the verdict against
   the artifact. On pass, hand you base + patch + expected tree ID + verdict.
4. You apply the patch on the pinned base, verify the tree, commit, push,
   open the PR.
5. Exercise a reject and verify the task stays out of the ready state. Restart
   the Controller mid-flight and verify that it marks a launch without an exit
   receipt `ambiguous` and returns the task to `queued` or, with an intact
   candidate patch, to `review_pending`. After a second interrupted worker or
   review attempt for the same task, verify that reconciliation escalates it
   with a reason and that the next run skips it.

Defer: remote poolctl dispatch, more worker adapters (Gemini, Vibe),
Mac scheduling, automated fair-use routing, concurrent jobs, the standing
Critic, durable model transcripts, the live graph.

## Riskiest assumptions to test (before building more)
1. Execution can be contained: a real noninteractive edit cannot reach
   GitHub/poolctl creds or other checkouts; timed-out processes die.
2. The review gate catches bad work: feed it a correct patch and a plausible
   one with a known regression; compare verdicts to your own; record model
   cost + your review time.
3. Execution survives ambiguous outcomes: drop the connection after a
   launch; recover by attempt ID; no stale publish, no duplicate run.
4. Local accounting is good enough to guide routing: watch two providers
   over a reset cycle; see if estimates change a real dispatch decision.
5. Adding a worker is small: integrate a second CLI with zero lifecycle or
   review-path changes.

## Prior art (what to reuse vs build)
- **Durable execution** is the validated pattern for agents surviving mid-run
  machine failure (Temporal's pi-temporal coding-agent fleet; Murmur, a
  coding-agent flock on Temporal; Agno AgentOS durable queue on SQLite/Postgres
  with idempotency keys + max_attempts + requeue). Reuse these primitives for
  the Controller instead of hand-rolling leasing/retry. Choice: a light
  SQLite durable-queue (Agno-style contract) vs full Temporal (heavier, more
  robust). Lean light for a personal system.
- **Patch-specific > general agents on token efficiency**, but general agents
  loop; studies show ~12% of compute burned on tasks no agent solves. Hard
  backing for the work-limit + one-revision-then-escalate rule.
- **OpenHands** (self-hostable, issue-to-PR unattended, event-stream arch)
  can be a worker backend rather than a hand-written issue->patch adapter;
  its event stream is a template for the visual plane.
- **LLM routers (LiteLLM self-hosted)** solve multi-model routing + cost
  tracking for API-key workers only (not CLI agents). Future API workers
  (OpenCode + DeepSeek key) ride a LiteLLM gateway that tracks real spend;
  CLI workers (Codex/Gemini/Vibe) stay adapter-based. Mixed fleet, still
  loosely coupled.
- **Skip heavy frameworks** (CrewAI/LangGraph) for a single-user system; the
  hand-rolled Controller is right. Borrow only durable execution.

## Open questions
- Critic: keep as an optional quota-sink, or drop entirely.
- Efficiency harness: which tool, is it worth the coupling.
- Cloud overseer (parked): observe + queue only, or a full cloud runner.
