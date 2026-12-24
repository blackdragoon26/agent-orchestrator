#!/usr/bin/env bash
# Review adapter: fresh-context Codex, read-only, judges the INTEGRATED result.
#   $1 = worktree dir (candidate already applied)
#   $2 = review_input.json (see workers/_review_prompt.sh for every field and
#         for the prompt itself, which every review adapter shares)
# Prints one JSON object on the last line: {"verdict":"pass"} or
# {"verdict":"reject","reason":"..."}.
# The model call goes through the run_worker
# wrapper from _scrub.sh like every other adapter. codex has no --time-limit
# flag, so the wall clock is a coreutils timeout AROUND that wrapper: the
# shared runaway guard's seconds (ORCH_RUNAWAY_SECONDS, default 1800), an
# explicit ORCH_REVIEW_TIMELIMIT or ORCH_VIBE_TIMELIMIT wins, and the lease's
# ORCH_WORK_LIMIT is the ceiling. codex has no --max-tokens flag either and the
# diff handed to the reviewer is never trimmed to a token budget.
set -u
SCRUB="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/_scrub.sh"
source "$SCRUB" || exit 3
source "$(dirname -- "$SCRUB")/_review_prompt.sh" || exit 3
WT="$1"; SPEC="$2"
[[ "$SPEC" = /* ]] || SPEC="$PWD/$SPEC"
CDPATH= cd -- "$WT" || exit 3
PROMPT="$(review_prompt "$SPEC")" || exit 3
# The one guard bounds this review: codex has no time flag, so its wall clock is
# the hard kill below -- the guard's seconds (ORCH_RUNAWAY_SECONDS, default
# 1800), an explicit ORCH_REVIEW_TIMELIMIT or ORCH_VIBE_TIMELIMIT wins, and the
# lease's ORCH_WORK_LIMIT is the ceiling when the runner set one. codex has no
# --max-tokens flag and the diff is never trimmed to a token budget, so a big
# patch is read whole.
LIMIT="$(time_limit "${ORCH_REVIEW_TIMELIMIT:-}" "${ORCH_VIBE_TIMELIMIT:-}")"
ARGS=(exec -c model_reasoning_effort=high -c approval_policy="never" --sandbox read-only "$PROMPT")
# The model call goes through the run_worker wrapper (env scrubbing included)
# like every other adapter. codex has no --time-limit flag, so the wall-clock
# cap is a hard kill around the wrapper: timeout cannot exec a shell
# function, so it runs a child bash that sources _scrub.sh and calls the same
# run_worker with the same argv.
if command -v timeout >/dev/null 2>&1; then
    timeout "$LIMIT" bash -c 'source "$1"; shift; run_worker codex "$@"' _ "$SCRUB" "${ARGS[@]}"
else
    run_worker codex "${ARGS[@]}"
fi
