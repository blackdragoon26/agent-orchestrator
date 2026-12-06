#!/usr/bin/env bash
# Review adapter: fresh-context Codex, read-only, returns a verdict as JSON.
#   $1 = review_input.json {task, acceptance, paths, patch_file}
# Prints one JSON object on the last line: {"verdict":"pass"} or
# {"verdict":"reject","reason":"..."}.
set -u
SPEC="$1"
DIR="$(dirname "$SPEC")"
cd "$DIR" || exit 3
get() { python3 -c 'import json,sys;print(json.load(open(sys.argv[1])).get(sys.argv[2]) or "")' "$SPEC" "$1"; }
TASK="$(get task)"; ACC="$(get acceptance)"; PF="$(get patch_file)"
PROMPT="You are a strict, skeptical code reviewer. Do not edit anything.
Task: ${TASK}
Acceptance: ${ACC}
Read the patch in this file: ${PF}
Judge whether it correctly and minimally does the task: no slop, no scope creep beyond the task, no obvious bug. Reject if unsure.
Output ONLY one JSON object as the final line, nothing after it:
{\"verdict\":\"pass\"}  or  {\"verdict\":\"reject\",\"reason\":\"<short reason>\"}"
codex exec -c model_reasoning_effort=high -c approval_policy="never" --sandbox read-only --skip-git-repo-check "$PROMPT" </dev/null
