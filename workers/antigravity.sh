#!/usr/bin/env bash
# Worker adapter: Google Antigravity (agy, headless). $1=workdir (git repo), $2=prompt file.
# agy has no --workdir, so cd into the checkout first. --dangerously-skip-permissions
# lets it edit files non-interactively (the checkout is disposable; the orchestrator
# captures the patch). It never commits or pushes.
set -u
source "$(dirname -- "${BASH_SOURCE[0]}")/_scrub.sh" || exit 3
WORKDIR="$1"; PROMPTFILE="$2"
CDPATH= cd -- "$WORKDIR" || exit 3
EFFORT="${ORCH_AGY_EFFORT:-high}"
if [ -n "${ORCH_AGY_TIMEOUT:-}" ]; then
    TIMEOUT="$ORCH_AGY_TIMEOUT"
elif [[ "${ORCH_WORK_LIMIT:-}" =~ ^[1-9][0-9]*$ ]]; then
    TIMEOUT="${ORCH_WORK_LIMIT}s"
else
    TIMEOUT="1400s"
fi
EXTRA=()
[ -n "${ORCH_AGY_MODEL:-}" ] && EXTRA+=(--model "$ORCH_AGY_MODEL")
run_worker agy -p "$(cat "$PROMPTFILE")" --dangerously-skip-permissions \
    --effort "$EFFORT" --print-timeout "$TIMEOUT" "${EXTRA[@]}"
