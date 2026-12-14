#!/usr/bin/env bash
# Test-only reviewer: always passes. $1=worktree $2=review_input.json
# Same bounded-review contract as the real adapters, without a model call:
# the token cap comes from the shared helpers in _scrub.sh —
# ORCH_REVIEW_MAXTOKENS when set, else scaled with the patch under review
# (min(600000, max(120000, 240 * changed lines in 'git diff <base>'))) —
# and the time cap is ORCH_REVIEW_TIMELIMIT (default 600 s; then
# ORCH_VIBE_TIMELIMIT, then ORCH_WORK_LIMIT capped at 600), and a simulated
# token-cap stop (ORCH_STUB_REVIEW_CAP=token) prints the one-line reason on
# stderr (naming the cap and the patch size) and exits 1, so the runner's
# token_limit path is testable without a model CLI.
# Output contract unchanged: one JSON verdict line.
set -u
source "$(dirname -- "${BASH_SOURCE[0]}")/_scrub.sh" || exit 3
WT="$1"; SPEC="$2"
[[ "$SPEC" = /* ]] || SPEC="$PWD/$SPEC"
CDPATH= cd -- "$WT" || exit 3
BASE="$(python3 -I -c 'import json,sys;print(json.load(open(sys.argv[1])).get(sys.argv[2]) or "")' "$SPEC" base)"
PATCH_LINES="$(review_patch_lines "$BASE")"
MAXTOKENS="$(review_token_budget "$PATCH_LINES")"
if [[ "${ORCH_STUB_REVIEW_CAP:-}" == "token" ]]; then
    review_token_cap_line "$MAXTOKENS" "$PATCH_LINES" >&2
    exit 1
fi
echo '{"verdict":"pass"}'
