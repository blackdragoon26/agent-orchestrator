#!/usr/bin/env bash
# Review adapter: fresh-context Codex, read-only, judges the INTEGRATED result.
#   $1 = worktree dir (candidate already applied, full repo readable)
#   $2 = review_input.json {task, acceptance, paths, base}
# Prints one JSON object on the last line: {"verdict":"pass"} or
# {"verdict":"reject","reason":"..."}.
set -u
source "$(dirname -- "${BASH_SOURCE[0]}")/_scrub.sh" || exit 3
WT="$1"; SPEC="$2"
[[ "$SPEC" = /* ]] || SPEC="$PWD/$SPEC"
CDPATH= cd -- "$WT" || exit 3
get() { python3 -I -c 'import json,sys;print(json.load(open(sys.argv[1])).get(sys.argv[2]) or "")' "$SPEC" "$1"; }
TASK="$(get task)"; ACC="$(get acceptance)"; BASE="$(get base)"
PROMPT="You are a strict, skeptical code reviewer. Do not edit anything.
You are inside the project working tree with the candidate change already applied.
Task that was requested:
${TASK}
Acceptance: ${ACC}
See exactly what changed with: git diff ${BASE}
You may read any file in this repo (DESIGN.md, fleet.py, config/, etc.) to judge correctness and fit. Do not penalize the change for files you can simply open yourself.
Pass only if the change correctly and minimally does the task with no obvious bug, scope creep, or slop. Reject otherwise, with a short concrete reason.
Output ONLY one JSON object as the final line, nothing after it:
{\"verdict\":\"pass\"}  or  {\"verdict\":\"reject\",\"reason\":\"<short reason>\"}"
run_worker codex exec -c model_reasoning_effort=high -c approval_policy="never" --sandbox read-only "$PROMPT"
