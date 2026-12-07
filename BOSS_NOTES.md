# Boss notes

## Preferences
- Drain Codex completely, it is expiring. Vibe and Antigravity only when the work has real value, never just to burn credits.
- Never push or publish. Sankalp applies patches and pushes from his own account. Commits are his, DCO signed off, short conventional message, no AI attribution lines.
- Wants to see and steer the work, not approve blind yes/no prompts.
- Blunt, honest feedback. No em dashes. Always say which machine a command runs on.
- Prefers loose coupling: adding or removing a worker should be one adapter file plus one config line.
- Avoid context-switching waste: keep tasks independent; a coherent multi-step job should stay with one provider.

## Lessons
- Reviewers judge the integrated result in a worktree with the whole repo, not a bare diff. A reviewer without repo context unfairly rejects work.
- Limit detection must only fire on a failed run (nonzero exit). Tasks about quotas mention "quota" in normal output.
- A review-time usage limit must keep the worker's patch and retry only the review, never redo the worker.
- Revisions must carry the reviewer's reason and the previous diff, or the worker repeats the same mistake.
- Acceptance checks of only `py_compile` let through code that does not run. Prefer acceptance checks that execute behavior.

## Friction
- Open: 7 orchestrator modules escalated on real edge cases (budget, memory, guardrails, events, metrics, gc, preflight). Reviewer reasons are in `fleet.py status`.
- Open: reviewer flagged that a gc that prunes attempt dirs can delete patches that `export` still needs, and that an inherited GIT_DIR can override `git -C`. Both apply to fleet.py itself.
- Open: `test_fleet.py` (Codex-generated) fails 2 of 3 tests.
