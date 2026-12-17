#!/usr/bin/env bash
# Review adapter: Mistral Vibe judges the integrated result. Runs inside the
# throwaway review worktree (candidate already applied), so any edits it makes
# are discarded; only its JSON verdict on stdout is used.
#   $1 = worktree dir, $2 = review_input.json {task, acceptance, paths, base,
#         optionally acceptance_result {"code": 0, "output_tail": "..."},
#         optionally arch_pin / tags_pin notes}
# The prompt itself lives once, in workers/_review_prompt.sh, so every review
# adapter hands its reviewer the same words. The run is driven by
# workers/_vibe_loop.py under the one shared runaway guard
# (ORCH_RUNAWAY_TOKENS / ORCH_RUNAWAY_SECONDS): a chunk that stops on a turn or
# token limit is continued silently in the same session, so the reviewer is told
# to finish its verdict instead of dying on a small cap. The token half counts
# NEW tokens only (output plus uncached input -- a cached prompt read is never
# charged) and scales with the critic model's context window
# (ORCH_CONTEXT_TOKENS, set by the runner from the catalog: 4 x the window,
# floored at 2000000 and capped at 16000000), while an explicit
# ORCH_RUNAWAY_TOKENS still wins. The wall clock is the guard's seconds
# (ORCH_RUNAWAY_SECONDS, default 1800), an explicit ORCH_REVIEW_TIMELIMIT or
# ORCH_VIBE_TIMELIMIT wins, and the lease's ORCH_WORK_LIMIT is the ceiling: never
# a 600 s cap.
# ORCH_MODEL / ORCH_EFFORT are the critic role's model and thinking level, set
# by the runner from the task's settings (ORCH_VIBE_MODEL / default as before).
set -u
source "$(dirname -- "${BASH_SOURCE[0]}")/_scrub.sh" || exit 3
source "$(dirname -- "${BASH_SOURCE[0]}")/_vibe_model.sh" || exit 3
source "$(dirname -- "${BASH_SOURCE[0]}")/_review_prompt.sh" || exit 3
WT="$1"; SPEC="$2"
[[ "$SPEC" = /* ]] || SPEC="$PWD/$SPEC"
CDPATH= cd -- "$WT" || exit 3
PROMPT="$(review_prompt "$SPEC")" || exit 3
run_vibe python3 -I "$VIBE_LOOP" --vibe vibe --workdir "$PWD" \
    --prompt "$PROMPT" --trust --auto-approve \
    --model "${ORCH_MODEL:-${ORCH_VIBE_MODEL:-}}" \
    --thinking "${ORCH_EFFORT:-high}" \
    --max-price "${ORCH_VIBE_MAXPRICE:-}" \
    --guard-tokens "$(runaway_tokens)" \
    --guard-seconds "$(time_limit "${ORCH_REVIEW_TIMELIMIT:-}" "${ORCH_VIBE_TIMELIMIT:-}")"
