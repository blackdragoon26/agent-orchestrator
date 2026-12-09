#!/usr/bin/env bash
# Worker adapter: Mistral Vibe (headless). $1=workdir (git repo), $2=prompt file.
# Edits files in the workdir only. Never commits or pushes; the orchestrator
# captures the patch. --auto-approve runs tools without prompting, --trust
# allows edits in this dir, --time-limit bounds the run.
set -u
source "$(dirname -- "${BASH_SOURCE[0]}")/_scrub.sh" || exit 3
source "$(dirname -- "${BASH_SOURCE[0]}")/_vibe_model.sh" || exit 3
WORKDIR="$1"; PROMPTFILE="$2"
CDPATH= cd -- "$WORKDIR" || exit 3
if [ -n "${ORCH_VIBE_TIMELIMIT:-}" ]; then
    LIMIT="$ORCH_VIBE_TIMELIMIT"
elif [[ "${ORCH_WORK_LIMIT:-}" =~ ^[1-9][0-9]*$ ]]; then
    LIMIT="$ORCH_WORK_LIMIT"
else
    LIMIT="1400"
fi
EXTRA=()
[ -n "${ORCH_VIBE_MAXPRICE:-}" ] && EXTRA+=(--max-price "$ORCH_VIBE_MAXPRICE")
[ -n "${ORCH_VIBE_MODEL:-}" ] && EXTRA+=(--model "$ORCH_VIBE_MODEL")
run_vibe vibe --workdir "$PWD" --trust --auto-approve --thinking high \
     --time-limit "$LIMIT" --output text --prompt-file "$PROMPTFILE" "${EXTRA[@]}"
