#!/usr/bin/env bash
# Test-only reviewer: always passes. $1=worktree $2=review_input.json
# Same contract as the real adapters, without a model call: the one shared
# runaway guard (ORCH_RUNAWAY_TOKENS / ORCH_RUNAWAY_SECONDS, default 2000000
# tokens / 1800 s) is the only limit, and a simulated stop at it
# (ORCH_STUB_REVIEW_CAP=guard) prints the one plain-words guard line on stderr
# and exits 1, so the runner's runaway-guard path is testable without a model
# CLI. Output contract unchanged: one JSON verdict line.
set -u
source "$(dirname -- "${BASH_SOURCE[0]}")/_scrub.sh" || exit 3
WT="$1"; SPEC="$2"
[[ "$SPEC" = /* ]] || SPEC="$PWD/$SPEC"
CDPATH= cd -- "$WT" || exit 3
if [[ "${ORCH_STUB_REVIEW_CAP:-}" == "guard" ]]; then
    printf 'stopped at runaway safety guard (%s tokens / %ss)\n' \
        "$(runaway_tokens)" "$(runaway_seconds)" >&2
    exit 1
fi
echo '{"verdict":"pass"}'
