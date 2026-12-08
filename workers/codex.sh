#!/usr/bin/env bash
# Worker adapter: codex.
#   $1 = workdir (a git repo)
#   $2 = prompt file
# Contract: edit files in the workdir ONLY. Do NOT commit, do NOT push.
# The orchestrator commits the resulting diff. --sandbox workspace-write
# confines writes to the workdir and blocks network + git, which is why the
# worker cannot commit even if it tried.
set -u
source "$(dirname -- "${BASH_SOURCE[0]}")/_scrub.sh" || exit 3
WORKDIR="$1"; PROMPTFILE="$2"
CDPATH= cd -- "$WORKDIR" || exit 3
EFFORT="${ORCH_CODEX_EFFORT:-high}"
run_worker codex exec -c "model_reasoning_effort=${EFFORT}" -c approval_policy="never" --sandbox workspace-write "$(cat "$PROMPTFILE")"
