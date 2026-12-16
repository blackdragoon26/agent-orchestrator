#!/usr/bin/env bash
# Worker adapter: codex.
#   $1 = workdir (a git repo)
#   $2 = prompt file
# Contract: edit files in the workdir ONLY. Do NOT commit, do NOT push.
# The orchestrator commits the resulting diff. --sandbox workspace-write
# confines writes to the workdir and blocks network + git, which is why the
# worker cannot commit even if it tried.
set -u
# Resolve and source the scrub helper by ABSOLUTE path BEFORE cd'ing into the
# checkout, like codex_review.sh: a relative invocation (bash workers/codex.sh
# wt) would otherwise resolve the path against the untrusted worktree after cd,
# where a candidate-supplied workers/_scrub.sh would be sourced. The prompt file
# is absolutized here for the same reason: it is read after the cd.
SCRUB="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/_scrub.sh"
source "$SCRUB" || exit 3
WORKDIR="$1"; PROMPTFILE="$2"
[[ "$PROMPTFILE" = /* ]] || PROMPTFILE="$PWD/$PROMPTFILE"
CDPATH= cd -- "$WORKDIR" || exit 3
EFFORT="${ORCH_CODEX_EFFORT:-high}"
LIMIT="$(time_limit "${ORCH_CODEX_TIMEOUT:-}")"
# codex has no --time-limit flag, so the wall clock is a hard kill around the
# run_worker wrapper: timeout cannot exec a shell function, so it runs a child
# bash that sources _scrub.sh and calls the same run_worker with the same argv.
if command -v timeout >/dev/null 2>&1; then
    timeout "$LIMIT" bash -c 'source "$1"; shift; run_worker codex "$@"' _ "$SCRUB" \
        exec -c "model_reasoning_effort=${EFFORT}" -c approval_policy="never" \
        --sandbox workspace-write "$(cat "$PROMPTFILE")"
else
    run_worker codex exec -c "model_reasoning_effort=${EFFORT}" -c approval_policy="never" \
        --sandbox workspace-write "$(cat "$PROMPTFILE")"
fi
