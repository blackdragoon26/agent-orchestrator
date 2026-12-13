#!/usr/bin/env bash
# Review adapter: Google Antigravity (agy) judges the integrated result in the
# throwaway review worktree (edits are discarded; only the JSON verdict on stdout
# is used). $1 = worktree dir, $2 = review_input.json {task, acceptance, paths, base,
#         optionally acceptance_result {"code": 0, "output_tail": "..."},
#         optionally arch_pin {"require_arch": ..., "runner_arch": ...}}
# Bounded like the other review adapters: the prompt names the touched paths and
# the reviewer reads only the diff and those files, and the run is capped by
# ORCH_REVIEW_MAXTOKENS (default 120000) / ORCH_REVIEW_TIMELIMIT (default
# 600 s; then ORCH_VIBE_TIMELIMIT, then ORCH_WORK_LIMIT capped at 600). agy
# takes the time cap as --print-timeout; it has no token flag, so the token
# budget is enforced by trimming the diff handed to the reviewer (head -c,
# ~4 chars per token), and a token-cap stop is reported on stderr in one line.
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
# Bounded review: a hard token cap and a tighter time cap, both overridable
# by env, in this order: ORCH_REVIEW_TIMELIMIT -> ORCH_VIBE_TIMELIMIT ->
# ORCH_WORK_LIMIT capped at 600 -> 600 s (the runner sets
# ORCH_REVIEW_TIMELIMIT to at most 600s for review leases). agy takes the
# time cap as --print-timeout.
if [[ "${ORCH_REVIEW_MAXTOKENS:-}" =~ ^[1-9][0-9]*$ ]]; then
    MAXTOKENS="$ORCH_REVIEW_MAXTOKENS"
else
    MAXTOKENS="120000"
fi
# agy has no --max-tokens flag: the token cap bites through the diff budget
# below (and the --print-timeout wall clock), not through a CLI flag.
DIFF_CHARS=$(( MAXTOKENS * 4 ))
if [[ "${ORCH_REVIEW_TIMELIMIT:-}" =~ ^[1-9][0-9]*$ ]]; then
    TIMEOUT="${ORCH_REVIEW_TIMELIMIT}s"
elif [ -n "${ORCH_VIBE_TIMELIMIT:-}" ]; then
    TIMEOUT="${ORCH_VIBE_TIMELIMIT}s"
elif [[ "${ORCH_WORK_LIMIT:-}" =~ ^[1-9][0-9]*$ ]]; then
    W="${ORCH_WORK_LIMIT}"
    if (( W > 600 )); then
        W="600"
    fi
    TIMEOUT="${W}s"
else
    TIMEOUT="600s"
fi
PROMPT="You are a strict, skeptical code reviewer. The working tree has the candidate change already applied.
Task that was requested:
${TASK}
${ACCEPTANCE_LINES}
${SCOPE_LINES}
The runner runs acceptance tests itself and gives you the result, do not try to run tests.
See exactly what changed with: git diff ${BASE} | head -c ${DIFF_CHARS} (the diff handed to you is capped at ${DIFF_CHARS} chars, about ${MAXTOKENS} tokens at 4 chars per token)
Pass only if the change correctly and minimally does the task with no obvious bug, scope creep, or slop. Reject otherwise, with a short concrete reason.
Output ONLY one JSON object as the final line, nothing after it:
{\"verdict\":\"pass\"}  or  {\"verdict\":\"reject\",\"reason\":\"<short reason>\"}"
EXTRA=()
[ -n "${ORCH_AGY_MODEL:-}" ] && EXTRA+=(--model "$ORCH_AGY_MODEL")
# agy's stdout is streamed (and captured) so a token-cap stop can be named on
# stderr in one line; the runner records a token_limit reason for it.
CAPLOG="$(mktemp "${TMPDIR:-/tmp}/review-cap.XXXXXX")"
trap 'rm -f "$CAPLOG"' EXIT
run_worker agy -p "$PROMPT" --dangerously-skip-permissions \
    --effort "${ORCH_AGY_EFFORT:-high}" --print-timeout "$TIMEOUT" "${EXTRA[@]}" | tee "$CAPLOG"
code="${PIPESTATUS[0]}"
if grep -qiE 'token[_ -]?limit|stopped at token|token cap' "$CAPLOG"; then
    echo "review: stopped at token cap" >&2
fi
exit "$code"
