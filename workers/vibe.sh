#!/usr/bin/env bash
# Worker adapter: Mistral Vibe (headless). $1=workdir (git repo), $2=prompt file.
# Edits files in the workdir only. Never commits or pushes; the orchestrator
# captures the patch. --auto-approve runs tools without prompting, --trust
# allows edits in this dir.
# The run is driven by workers/_vibe_loop.py under the one shared runaway guard
# (ORCH_RUNAWAY_TOKENS / ORCH_RUNAWAY_SECONDS, 2000000 tokens / 1800 s): a
# chunk that stops on a turn or token limit is continued silently in the same
# session, so the worker only ends when the work is finished or the guard
# trips. No small --max-turns/--max-tokens ever reaches vibe.
# ORCH_MODEL / ORCH_EFFORT are the worker role's model and thinking level, set
# by the runner from the task's settings (ORCH_VIBE_MODEL and the loop's own
# default as before): a task pinned to DeepSeek runs DeepSeek through the same
# Mistral/Vibe plan, with no separate key anywhere.
set -u
source "$(dirname -- "${BASH_SOURCE[0]}")/_scrub.sh" || exit 3
source "$(dirname -- "${BASH_SOURCE[0]}")/_vibe_model.sh" || exit 3
WORKDIR="$1"; PROMPTFILE="$2"
CDPATH= cd -- "$WORKDIR" || exit 3
run_vibe python3 -I "$VIBE_LOOP" --vibe vibe --workdir "$PWD" \
    --prompt-file "$PROMPTFILE" --trust --auto-approve \
    --model "${ORCH_MODEL:-${ORCH_VIBE_MODEL:-}}" \
    --thinking "${ORCH_EFFORT:-high}" \
    --max-price "${ORCH_VIBE_MAXPRICE:-}" \
    --guard-tokens "$(runaway_tokens)" \
    --guard-seconds "$(time_limit "${ORCH_VIBE_TIMELIMIT:-}")"
