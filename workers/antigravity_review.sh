#!/usr/bin/env bash
# Review adapter: Google Antigravity (agy) judges the integrated result in the
# throwaway review worktree (edits are discarded; only the JSON verdict on stdout
# is used). $1 = worktree dir, $2 = review_input.json {task, acceptance, paths, base,
#         optionally acceptance_result {"code": 0, "output_tail": "..."}}
set -u
source "$(dirname -- "${BASH_SOURCE[0]}")/_scrub.sh" || exit 3
WT="$1"; SPEC="$2"
[[ "$SPEC" = /* ]] || SPEC="$PWD/$SPEC"
CDPATH= cd -- "$WT" || exit 3
get() { python3 -I -c 'import json,sys;print(json.load(open(sys.argv[1])).get(sys.argv[2]) or "")' "$SPEC" "$1"; }
TASK="$(get task)"; ACC="$(get acceptance)"; BASE="$(get base)"
# Acceptance status lines for the prompt, read from the spec with python3 -I
# (isolated mode, so an untrusted json.py in the worktree cannot hijack stdlib
# imports). The acceptance output is untrusted text: it only ever moves through
# variables (never eval), so it reaches the prompt literally and is never
# executed. The trailing sentinel stops command substitution from eating the
# tail's own trailing newlines.
ACCEPTANCE_LINES="$(python3 -I - "$SPEC" "$ACC" <<'PY'
import json
import sys

spec = json.load(open(sys.argv[1]))
acc = sys.argv[2]
if acc.strip():
    print("Acceptance: " + acc)
else:
    print("No acceptance check was given.")
result = spec.get("acceptance_result")
if isinstance(result, dict) and result.get("code") == 0:
    tail = result.get("output_tail")
    tail = tail[-2000:] if isinstance(tail, str) else ""
    print("The acceptance check already ran on this exact tree and PASSED (exit 0).")
    print("Command: " + acc)
    print("Output (last lines):")
    sys.stdout.write(tail)
    sys.stdout.write("\x01")
PY
)"
SENTINEL=$'\x01'
ACCEPTANCE_LINES="${ACCEPTANCE_LINES%"$SENTINEL"}"
PROMPT="You are a strict, skeptical code reviewer. The working tree has the candidate change already applied.
Task that was requested:
${TASK}
${ACCEPTANCE_LINES}
The runner runs acceptance tests itself and gives you the result, do not try to run tests.
See exactly what changed with: git diff ${BASE}
Read any file in this repo to judge correctness and fit. Do not penalize the change for files you can open yourself.
Pass only if the change correctly and minimally does the task with no obvious bug, scope creep, or slop. Reject otherwise with a short concrete reason.
Output ONLY one JSON object as the final line, nothing after it:
{\"verdict\":\"pass\"}  or  {\"verdict\":\"reject\",\"reason\":\"<short reason>\"}"
if [ -n "${ORCH_AGY_TIMEOUT:-}" ]; then
    TIMEOUT="$ORCH_AGY_TIMEOUT"
elif [[ "${ORCH_WORK_LIMIT:-}" =~ ^[1-9][0-9]*$ ]]; then
    TIMEOUT="${ORCH_WORK_LIMIT}s"
else
    TIMEOUT="1200s"
fi
EXTRA=()
[ -n "${ORCH_AGY_MODEL:-}" ] && EXTRA+=(--model "$ORCH_AGY_MODEL")
run_worker agy -p "$PROMPT" --dangerously-skip-permissions \
    --effort "${ORCH_AGY_EFFORT:-high}" --print-timeout "$TIMEOUT" "${EXTRA[@]}"
