# Boss notes

## Preferences
- Work in a loop without waiting: check status, verify ready patches, queue follow-ups, keep 4 active. Message only for patches ready to apply, Codex hitting its limit, or a decision. Keep checks short.
- Drain Codex completely, it is expiring. Vibe and Antigravity only when the work has real value, never just to burn credits.
- Never push or publish. Sankalp applies patches and pushes from his own account. Commits are his, DCO signed off, short conventional message, no AI attribution lines.
- Wants to see and steer the work, not approve blind yes/no prompts.
- 2026-12-07: Codex only (vibe/antigravity disabled in workers.json). Codex reviews its own work; the Boss is the cross-check before export.
- No task is ever accepted on py_compile alone. Every task needs a behavioral test.
- A second Boss runs on the Myprod repo with its own fleet. This Boss stays on agent-orchestrator and never touches ~/Myprod.
- Boss 2's fleet: FLEET_HOME ~/.fleet-phase3, log ~/burn-phase3.log, engine ~/ao-phase3 (git worktree of this repo, branch phase3-engine), burner `--pool 2`. Never touch any of it, not even to read. Ours: ~/.fleet, ~/burn.log, burner `--pool 4`.
- Once Codex runs dry, Vibe and Antigravity quotas are shared with Boss 2. Tell Sankalp when Codex runs dry.
- Until step 5 lands: if Codex runs dry, tell Sankalp and flip workers.json by hand (enable vibe + antigravity).
- Blunt, honest feedback. No em dashes. Always say which machine a command runs on.
- Prefers loose coupling: adding or removing a worker should be one adapter file plus one config line.
- Avoid context-switching waste: keep tasks independent; a coherent multi-step job should stay with one provider.

## Lessons
- Reviewers judge the integrated result in a worktree with the whole repo, not a bare diff. A reviewer without repo context unfairly rejects work.
- Limit detection must only fire on a failed run (nonzero exit). Tasks about quotas mention "quota" in normal output.
- A review-time usage limit must keep the worker's patch and retry only the review, never redo the worker.
- Revisions must carry the reviewer's reason and the previous diff, or the worker repeats the same mistake.
- Acceptance checks of only `py_compile` let through code that does not run. Prefer acceptance checks that execute behavior.
- Proof: the batch-1 `memory` and `guardrails` patches (both 'ready') failed 16 of 19 behavioral tests; guardrails failed open on a missing config. `events` passed review but one crashed write poisons read_since forever.
- Pattern that works: keep the canonical test in `acceptance/`, embed it verbatim in the task, forbid editing it, and rerun the canonical copy on the exported patch.
- A task spec must not cite a DESIGN.md section that does not exist; the worker invents the spec.
- memory2 escalated after one revision on edge cases the spec never stated (backslash names, lessons.md without a trailing newline). Spell out edge cases up front; resubmitted as memory3.
- Canonical tests must not depend on uncommitted working-tree changes (the worker's base is HEAD). Stub instead.
- gc verified on a copy of ~/.fleet (2026-12-07): 136 -> 27 dirs, no export patch or live attempt lost. Escalated tasks lose all their patches.

- gc_v3 (2026-12-07): round-1 reviewer rejected behavior the canonical test requires (keeping receipted non-fleet-wt- worktrees); the round-2 "fix" then failed the test. When a spec choice looks odd to a reviewer, state the reason in the spec. Always test every escalated candidate, not just the last one.

- Codex window 2026-12-07 16:31 to 18:28 hit the limit after 60 calls (31 worker incl. 2 limit hits, 29 review), about 2h of continuous pool-4 use; resets 21:31. est_calls 40 is low, but test_status_budget pins 40 (remaining=37), so let budget_calibrate learn it instead of editing workers.json.

## Friction
- Open: 7 orchestrator modules escalated on real edge cases (budget, memory, guardrails, events, metrics, gc, preflight). Reviewer reasons are in `fleet.py status`.
- Open: reviewer flagged that a gc that prunes attempt dirs can delete patches that `export` still needs, and that an inherited GIT_DIR can override `git -C`. Both apply to fleet.py itself.
- Decided: reconcile keeps requeueing, escalates after 2 interrupted attempts (task reconcile_policy).
- Open: fleet.py never runs the acceptance command; 'ready' only means a reviewer said pass. Fix: run acceptance in the review worktree and auto-reject on nonzero exit (fold into the phase-2 wiring task).
- Fixed: "bin": "agy" added to workers.json (uncommitted until Sankalp commits).
- config_validate.py stale vs current schema: queued as config_validate_v2.
- est_calls for codex set to 40 (2026-12-07): the one window that ran dry (about 11:00 to the 14:17 limit) had 40 attributable Codex worker runs plus up to 38 reviews whose provider is not recorded. Review receipts lack `cmd`; fix in step 5 so calibration works. Nothing auto-corrects est_calls yet.
- My 2b spec took the window start as the first call in the last 5h, which is wrong under continuous use (always claims an imminent reset). Fix test: acceptance/test_budget_window.py, queue after budget_waste is applied.
- memory escalated 3 times (memory2-4), each on a new, narrower edge case; memory4's last candidate passes all 12 canonical tests, with O_NOFOLLOW + dir_fd + flock. Its last rejects were check-then-write symlink races, out of scope for a single-user local folder. Recommended applying the escalated candidate instead of a 5th attempt. Lesson: state the threat model in the spec (single-user, no concurrent attacker) or reviewers keep raising the bar.
- Reviewers flip-flop: preflight_v2 was rejected once for allowing lazy fetch, then for the --no-lazy-fetch flag (Git 2.44+). When escalating, merge both reasons into one spec.
- Reviewers reject for stale docs outside the task's paths (reconcile_policy: README.md, SCHEMA.md). Include the docs that describe the behavior in paths.
- ~/ao-phase3 shares this repo's .git, so `git worktree list` here shows Boss 2's fleet-wt-* worktrees too. Name-based pruning is unsafe; gc_v3 prunes only worktrees named as `checkout` in our own receipts. /tmp/fleet-wt-vwrcp9dc (14:25, 6c61fc1) has no receipt, probably an old review worktree of ours: Sankalp removes it by hand.
- Codex window 2 (from 16:31): 36 calls by 16:59 with no limit yet, so est_calls=40 is likely low. metrics_providers will give the counts to calibrate.
- Friction: with a second fleet on this machine, `pgrep -af "fleet.py burn"` and ~/burn.log are ambiguous. Identify our burner by /proc/<pid>/cwd == ~/agent-orchestrator. The second fleet must use its own FLEET_HOME and log, or it shares fleet.db, limit flags and usage.json with us.
- Open: guardrails.is_excluded_process fails open on a broken config. Fold into step 5.
- Friction: chained commands containing rm -rf or copies of ~/.fleet get denied by the permission prompt. Run them as single, simple commands.
- Stale fleet worktrees: cause is drop_worktree running only in `finally`, which SIGTERM/SIGKILL on burner restart skips. Pruning queued as gc_v2 --worktrees; the SIGTERM handler (raise SystemExit so finally runs) goes in step 5.

## Step 5 (fleet.py wiring): split into 3 serial tasks, each queued after the previous is applied
- 2026-12-07: step5a APPLIED (f51154e, round-1 candidate; Sankalp accepted the slow-hook shutdown case). config_fallback applied. guardrails_proc revising (catch Exception, not BaseException).
- NEXT step5b (jobs/phase2-k.jsonl, written): memory context + lessons, acceptance before review, requeue reset, budget.record_limit. Queue once budget_calibrate is applied.
- THEN step5c (jobs/phase2-l.jsonl, written): fallback tiers in pick, no self-review for non-drain workers, no-spin on review_pending, persisted fallback mode + burn.log lines, FLEET_CONFIG (Sankalp 2026-12-07: every fleet.py test sets it via fleet_testenv.py, PATH shims kept as second net), docs. Queue after step5b is applied. USAGE.md dropped from 5c: usage_doc_v2 escalated on 4 factual errors (ORCH_REVIEW_CMD gets 2 args; --cooldown is only the sleep between passes, benching uses FLEET_COOLDOWN; would_waste reads budget.db read-only; watch never opens fleet.db; also false "read-only" claims), so rewrite USAGE.md once after 5c with those facts in the spec (jobs/phase2-m.jsonl usage_doc_v3, written; queue after 5c is applied). memory/*/lessons.md git-ignored, brief.md committed (Sankalp). Does NOT edit workers.json: Boss adds "fallback": true to vibe/antigravity at apply time (Sankalp has an uncommitted workers.json). After 5b is verified, switch test_step5b (root + acceptance) to fleet_testenv.guard too.
Original item list:
- guardrails: assert_allowed on repo at submit, worktree before launch, every patch path before ready. is_excluded_process fails closed.
- budget: record(worker, seconds, kind) after every worker and review run. Review start.json records `cmd` and provider.
- memory: prepend memory.context_for(project) to worker prompts; append_lesson on reject/escalate.
- acceptance: run the task's acceptance command in the review worktree; nonzero exit rejects without spending a review.
- SIGTERM handler raising SystemExit so drop_worktree runs.
- Review start.json records `checkout` and `provider` (worker start.json records `provider` too).
- Manual `requeue` resets the task's interrupted-attempt count (e.g. store a requeue timestamp and count only ambiguous attempts after it).
- fallback mode: workers.json `"fallback": true` means picked only when every drain provider is benched or disabled. Set vibe and antigravity enabled + fallback. Fallback work keeps cross-model review (vibe writes, antigravity reviews, or reverse). Log `codex benched, falling back` to burn.log once per switch, and `codex back, resuming` when it returns; codex first again as soon as it is off the bench. config_validate allows `fallback` (bool).

## After step 5 (2026-12-07)
- Step 5 complete (c44d01c). Burner restarted on it 21:18. First live fallback at 21:20: "codex benched, falling back to vibe". memory/agent-orchestrator/brief.md auto-created 21:20 (template; Sankalp fills it in and commits; lessons.md git-ignored).
- usage_doc_v3 (USAGE.md) running.
- bench_reset QUEUED (jobs/phase2-n.jsonl): parse_reset + bench until printed reset, JSON limit flag, old-format flags keep mtime rule.
- close_cmd WRITTEN (jobs/phase2-o.jsonl): queue after bench_reset AND usage_doc_v3 are applied; it also updates USAGE.md (close, status --all, new bench rule) because test_usage_doc requires every subcommand documented.
