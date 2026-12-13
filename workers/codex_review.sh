#!/usr/bin/env bash
# Review adapter: fresh-context Codex, read-only, judges the INTEGRATED result.
#   $1 = worktree dir (candidate already applied)
#   $2 = review_input.json {task, acceptance, paths, base,
#         optionally arch_pin {"require_arch": ..., "runner_arch": ...}}
# Prints one JSON object on the last line: {"verdict":"pass"} or
# {"verdict":"reject","reason":"..."}.
# Bounded like the other review adapters: the prompt names the touched paths
# and the reviewer reads only the diff and those files, and the run is capped
# by ORCH_REVIEW_MAXTOKENS (default 120000) / ORCH_REVIEW_TIMELIMIT (default
# 600 s; then ORCH_VIBE_TIMELIMIT, then ORCH_WORK_LIMIT capped at 600). The
# model call goes through the run_worker wrapper from _scrub.sh like every
# other adapter. codex has no --time-limit flag, so the wall-clock cap is a
# coreutils timeout AROUND that wrapper; codex has no --max-tokens flag
# either, so the token budget is enforced by trimming the diff handed to the
# reviewer (head -c, ~4 chars per token). A token-cap stop in the output is
# reported on stderr in one line.
set -u
SCRUB="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/_scrub.sh"
source "$SCRUB" || exit 3
WT="$1"; SPEC="$2"
[[ "$SPEC" = /* ]] || SPEC="$PWD/$SPEC"
CDPATH= cd -- "$WT" || exit 3
get() { python3 -I -c 'import json,sys;print(json.load(open(sys.argv[1])).get(sys.argv[2]) or "")' "$SPEC" "$1"; }
TASK="$(get task)"; ACC="$(get acceptance)"; BASE="$(get base)"
# Reading scope for the prompt, from the spec: the touched paths (whitespace
# collapsed, at most 40), each touched module's own test file when one exists,
# the read-only instruction, and the arch-pin note on an arch mismatch.
SCOPE_LINES="$(python3 -I - "$SPEC" <<'PY'
import json
import os
import sys

spec = json.load(open(sys.argv[1]))
lines = []
all_paths = (spec.get("paths") or "").split()
paths = all_paths[:40]
if paths:
    head = "Touched paths (this change may only touch these):"
    if len(all_paths) > 40:
        head = "Touched paths (first 40 of %d):" % len(all_paths)
    lines.append(head + " " + " ".join(paths))
    tests = []
    for path in paths:
        base = os.path.basename(path)
        if base.endswith(".py") and not base.startswith("test_"):
            stem = base[:-3]
            folder = os.path.dirname(path)
            for cand in (os.path.join(folder, "test_%s.py" % stem),
                         os.path.join("tests", "test_%s.py" % stem),
                         "test_%s.py" % stem):
                if os.path.isfile(cand):
                    tests.append(cand)
                    break
    if tests:
        lines.append("When a touched file is a module you may also read its own test file: "
                     + " ".join(sorted(set(tests))))
    lines.append("Read ONLY the diff, the touched paths above and those test files. "
                 "Stop reading as soon as you can decide. Do not explore the rest of the repo.")
else:
    lines.append("No touched paths were declared: read ONLY the diff. "
                 "Stop reading as soon as you can decide. Do not explore the rest of the repo.")
pin = spec.get("arch_pin")
if isinstance(pin, dict) and pin.get("require_arch"):
    lines.append("NOTE: the acceptance result was produced on %s for a task pinned to %s, "
                 "so a pass is not evidence about that arch - judge by reading and say so in the verdict."
                 % (pin.get("runner_arch") or "an unknown arch", pin["require_arch"]))
print("\n".join(lines))
PY
)"
# Bounded review: a hard token cap and a tighter time cap, both overridable by
# env, in this order: ORCH_REVIEW_TIMELIMIT -> ORCH_VIBE_TIMELIMIT ->
# ORCH_WORK_LIMIT capped at 600 -> 600 s (the runner sets
# ORCH_REVIEW_TIMELIMIT to at most 600s for review leases).
if [[ "${ORCH_REVIEW_MAXTOKENS:-}" =~ ^[1-9][0-9]*$ ]]; then
    MAXTOKENS="$ORCH_REVIEW_MAXTOKENS"
else
    MAXTOKENS="120000"
fi
# codex has no --max-tokens flag: the token cap bites through the diff budget
# below (and the wall-clock kill), not through a CLI flag.
DIFF_CHARS=$(( MAXTOKENS * 4 ))
if [[ "${ORCH_REVIEW_TIMELIMIT:-}" =~ ^[1-9][0-9]*$ ]]; then
    LIMIT="$ORCH_REVIEW_TIMELIMIT"
elif [ -n "${ORCH_VIBE_TIMELIMIT:-}" ]; then
    LIMIT="$ORCH_VIBE_TIMELIMIT"
elif [[ "${ORCH_WORK_LIMIT:-}" =~ ^[1-9][0-9]*$ ]]; then
    LIMIT="${ORCH_WORK_LIMIT}"
    if (( LIMIT > 600 )); then
        LIMIT="600"
    fi
else
    LIMIT="600"
fi
PROMPT="You are a strict, skeptical code reviewer. Do not edit anything.
You are inside the project working tree with the candidate change already applied.
Task that was requested:
${TASK}
Acceptance: ${ACC}
${SCOPE_LINES}
See exactly what changed with: git diff ${BASE} | head -c ${DIFF_CHARS} (the diff handed to you is capped at ${DIFF_CHARS} chars, about ${MAXTOKENS} tokens at 4 chars per token)
Pass only if the change correctly and minimally does the task with no obvious bug, scope creep, or slop. Reject otherwise, with a short concrete reason.
Output ONLY one JSON object as the final line, nothing after it:
{\"verdict\":\"pass\"}  or  {\"verdict\":\"reject\",\"reason\":\"<short reason>\"}"
ARGS=(exec -c model_reasoning_effort=high -c approval_policy="never" --sandbox read-only "$PROMPT")
# The model call goes through the run_worker wrapper (env scrubbing included)
# like every other adapter. codex has no --time-limit flag, so the wall-clock
# cap is a hard kill around the wrapper: timeout cannot exec a shell
# function, so it runs a child bash that sources _scrub.sh and calls the same
# run_worker with the same argv.
CAPLOG="$(mktemp "${TMPDIR:-/tmp}/review-cap.XXXXXX")"
trap 'rm -f "$CAPLOG"' EXIT
if command -v timeout >/dev/null 2>&1; then
    timeout "$LIMIT" bash -c 'source "$1"; shift; run_worker codex "$@"' _ "$SCRUB" "${ARGS[@]}" | tee "$CAPLOG"
else
    run_worker codex "${ARGS[@]}" | tee "$CAPLOG"
fi
code="${PIPESTATUS[0]}"
if grep -qiE 'token[_ -]?limit|stopped at token|token cap' "$CAPLOG"; then
    echo "review: stopped at token cap" >&2
fi
exit "$code"
