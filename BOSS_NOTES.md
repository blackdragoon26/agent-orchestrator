# Boss notes

## Preferences
- Drain Codex completely, it is expiring. Vibe and Antigravity only when the work has real value, never just to burn credits.
- Never push or publish. Sankalp applies patches and pushes from his own account. Commits are his, DCO signed off, short conventional message, no AI attribution lines.
- Wants to see and steer the work, not approve blind yes/no prompts.
- 2026-12-07: Codex only (vibe/antigravity disabled in workers.json). Codex reviews its own work; the Boss is the cross-check before export.
- No task is ever accepted on py_compile alone. Every task needs a behavioral test.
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

## Friction
- Open: 7 orchestrator modules escalated on real edge cases (budget, memory, guardrails, events, metrics, gc, preflight). Reviewer reasons are in `fleet.py status`.
- Open: reviewer flagged that a gc that prunes attempt dirs can delete patches that `export` still needs, and that an inherited GIT_DIR can override `git -C`. Both apply to fleet.py itself.
- Open: `test_fleet.py` fails 2 tests because reconcile() now requeues interrupted work, while the test and DESIGN.md say escalate. Needs Sankalp's call on the policy.
- Open: fleet.py never runs the acceptance command; 'ready' only means a reviewer said pass. Fix: run acceptance in the review worktree and auto-reject on nonzero exit (fold into the phase-2 wiring task).
- Open: preflight looks for a binary named after the worker; antigravity's CLI is `agy`. Fix: add "bin": "agy" to its workers.json entry.
- Open: 3 stale fleet worktrees in /tmp at 6c61fc1 (fleet-wt-*). gc or drop_worktree is not cleaning them.
