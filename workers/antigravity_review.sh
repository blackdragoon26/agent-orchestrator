#!/usr/bin/env bash
# Review adapter: Google Antigravity (agy) judges the integrated result in the
# throwaway review worktree (edits are discarded; only the JSON verdict on
# stdout is used). $1 = worktree dir, $2 = review_input.json (see
# workers/_review_prompt.sh for every field and for the prompt itself, which
# all review adapters share).
# agy has no token flag, so the one limit is the shared runaway guard's wall
# clock (ORCH_RUNAWAY_SECONDS, default 1800 s), taken as --print-timeout; an
# explicit ORCH_REVIEW_TIMELIMIT or ORCH_VIBE_TIMELIMIT wins, and the lease's
# ORCH_WORK_LIMIT is the ceiling. The diff handed to the reviewer is never
# trimmed to a token budget.
# ORCH_MODEL / ORCH_EFFORT are the critic role's model and effort level, set by
# the runner from the task's settings (ORCH_AGY_* and "high" as before). agy is
# only handed --effort for a model that takes one: the Gemini family carries its
# effort in its name (see _agy_effort.sh).
set -u
source "$(dirname -- "${BASH_SOURCE[0]}")/_scrub.sh" || exit 3
source "$(dirname -- "${BASH_SOURCE[0]}")/_agy_effort.sh" || exit 3
source "$(dirname -- "${BASH_SOURCE[0]}")/_review_prompt.sh" || exit 3
WT="$1"; SPEC="$2"
[[ "$SPEC" = /* ]] || SPEC="$PWD/$SPEC"
CDPATH= cd -- "$WT" || exit 3
PROMPT="$(review_prompt "$SPEC")" || exit 3
TIMEOUT="$(time_limit "${ORCH_REVIEW_TIMELIMIT:-}" "${ORCH_VIBE_TIMELIMIT:-}")s"
MODEL="${ORCH_MODEL:-${ORCH_AGY_MODEL:-}}"
EFFORT="${ORCH_EFFORT:-${ORCH_AGY_EFFORT:-high}}"
# agy is handed --model only for a model the runner named, so EXTRA is empty
# whenever nobody did. Expanding an empty array with the [@] subscript is an
# unbound-variable error under `set -u` in bash 3.2 (stock macOS), so it is
# expanded guarded, the form that is safe on every bash.
EXTRA=()
[ -n "$MODEL" ] && EXTRA+=(--model "$MODEL")
agy_takes_effort_flag "$MODEL" && EXTRA+=(--effort "$EFFORT")
export SSH_CONNECTION="${SSH_CONNECTION:-127.0.0.1 0 127.0.0.1 22}"
run_worker agy -p "$PROMPT" --dangerously-skip-permissions \
    --print-timeout "$TIMEOUT" ${EXTRA[@]+"${EXTRA[@]}"}
