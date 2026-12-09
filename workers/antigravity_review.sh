#!/usr/bin/env bash
# Review adapter: Google Antigravity (agy) judges the integrated result in the
# throwaway review worktree (edits are discarded; only the JSON verdict on stdout
# is used). $1 = worktree dir, $2 = review_input.json {task, acceptance, paths, base}
set -u
source "$(dirname -- "${BASH_SOURCE[0]}")/_scrub.sh" || exit 3
WT="$1"; SPEC="$2"
CDPATH= cd -- "$WT" || exit 3
get() { python3 -c 'import json,sys;print(json.load(open(sys.argv[1])).get(sys.argv[2]) or "")' "$SPEC" "$1"; }
TASK="$(get task)"; ACC="$(get acceptance)"; BASE="$(get base)"
PROMPT="You are a strict, skeptical code reviewer. The working tree has the candidate change already applied.
Task that was requested:
${TASK}
Acceptance: ${ACC}
The runner runs acceptance tests itself and gives you the result, do not try to run tests.
See exactly what changed with: git diff ${BASE}
Read any file in this repo to judge correctness and fit. Do not penalize the change for files you can open yourself.
Pass only if the change correctly and minimally does the task with no obvious bug, scope creep, or slop. Reject otherwise with a short concrete reason.
Output ONLY one JSON object as the final line, nothing after it:
{\"verdict\":\"pass\"}  or  {\"verdict\":\"reject\",\"reason\":\"<short reason>\"}"
run_worker agy -p "$PROMPT" --dangerously-skip-permissions \
    --effort "${ORCH_AGY_EFFORT:-high}" --print-timeout "${ORCH_AGY_TIMEOUT:-1200s}"
