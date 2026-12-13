#!/usr/bin/env bash
# Test-only reviewer: always passes. $1=worktree $2=review_input.json
# Same bounded-review contract as the real adapters, without a model call:
# the caps come from ORCH_REVIEW_MAXTOKENS (default 120000) /
# ORCH_REVIEW_TIMELIMIT (default 600 s; then ORCH_VIBE_TIMELIMIT, then
# ORCH_WORK_LIMIT capped at 600), and a simulated token-cap stop
# (ORCH_STUB_REVIEW_CAP=token) prints the one-line reason on stderr and exits
# 1, so the runner's token_limit path is testable without a model CLI.
# Output contract unchanged: one JSON verdict line.
set -u
if [[ "${ORCH_STUB_REVIEW_CAP:-}" == "token" ]]; then
    echo "review: stopped at token cap" >&2
    exit 1
fi
echo '{"verdict":"pass"}'
