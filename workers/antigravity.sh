#!/usr/bin/env bash
# Worker adapter: Google Antigravity (agy, headless). $1=workdir (git repo), $2=prompt file.
# agy has no --workdir, so cd into the checkout first. --dangerously-skip-permissions
# lets it edit files non-interactively (the checkout is disposable; the orchestrator
# captures the patch). It never commits or pushes.
# ORCH_MODEL / ORCH_EFFORT are the worker role's model and effort level, set by
# the runner from the task's settings (ORCH_AGY_MODEL / ORCH_AGY_EFFORT and
# "high" as before). agy is only handed --effort for a model that takes one: the
# Gemini family carries its effort in its name (see _agy_effort.sh).
set -u
source "$(dirname -- "${BASH_SOURCE[0]}")/_scrub.sh" || exit 3
source "$(dirname -- "${BASH_SOURCE[0]}")/_agy_effort.sh" || exit 3
WORKDIR="$1"; PROMPTFILE="$2"
CDPATH= cd -- "$WORKDIR" || exit 3
MODEL="${ORCH_MODEL:-${ORCH_AGY_MODEL:-}}"
EFFORT="${ORCH_EFFORT:-${ORCH_AGY_EFFORT:-high}}"
# agy has no token flag: its one limit is the shared runaway guard's wall clock
# (ORCH_RUNAWAY_SECONDS, default 1800 s), an explicit ORCH_AGY_TIMEOUT wins (in
# the "900", "900s" or "30m" form), and the lease's ORCH_WORK_LIMIT is the
# ceiling when the runner set one.
AGY_TIMEOUT="${ORCH_AGY_TIMEOUT:-}"
if [[ "$AGY_TIMEOUT" =~ ^([1-9][0-9]*)([sm]?)$ ]]; then
    AGY_TIMEOUT="${BASH_REMATCH[1]}"
    if [ "${BASH_REMATCH[2]}" = "m" ]; then
        AGY_TIMEOUT=$(( AGY_TIMEOUT * 60 ))
    fi
else
    # Not a duration: the shared guard's seconds stand, never an empty flag.
    AGY_TIMEOUT=""
fi
TIMEOUT="$(time_limit "$AGY_TIMEOUT")s"
# agy is handed --model only for a model the runner named, so EXTRA is empty
# whenever nobody did. Expanding an empty array with the [@] subscript is an
# unbound-variable error under `set -u` in bash 3.2 (stock macOS), so it is
# expanded guarded, the form that is safe on every bash.
EXTRA=()
[ -n "$MODEL" ] && EXTRA+=(--model "$MODEL")
agy_takes_effort_flag "$MODEL" && EXTRA+=(--effort "$EFFORT")
# agy only finds its saved sign-in under a systemd service on Linux when
# SSH_CONNECTION is set.
export SSH_CONNECTION="${SSH_CONNECTION:-127.0.0.1 0 127.0.0.1 22}"
run_worker agy -p "$(cat "$PROMPTFILE")" --dangerously-skip-permissions \
    --print-timeout "$TIMEOUT" ${EXTRA[@]+"${EXTRA[@]}"}
