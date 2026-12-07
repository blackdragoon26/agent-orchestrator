#!/usr/bin/env bash
# Worker adapter: Google Antigravity (agy, headless). $1=workdir (git repo), $2=prompt file.
# agy has no --workdir, so cd into the checkout first. --dangerously-skip-permissions
# lets it edit files non-interactively (the checkout is disposable; the orchestrator
# captures the patch). It never commits or pushes.
set -u
WORKDIR="$1"; PROMPTFILE="$2"
cd "$WORKDIR" || exit 3
EFFORT="${ORCH_AGY_EFFORT:-high}"
TIMEOUT="${ORCH_AGY_TIMEOUT:-1400s}"
EXTRA=()
[ -n "${ORCH_AGY_MODEL:-}" ] && EXTRA+=(--model "$ORCH_AGY_MODEL")
agy -p "$(cat "$PROMPTFILE")" --dangerously-skip-permissions \
    --effort "$EFFORT" --print-timeout "$TIMEOUT" "${EXTRA[@]}"
exit $?
