#!/usr/bin/env bash
# Review adapter: fresh-context Codex, read-only, judges the INTEGRATED result.
#   $1 = worktree dir (candidate already applied)
#   $2 = review_input.json {task, acceptance, paths, base,
#         optionally arch_pin {"require_arch": ..., "runner_arch": ...}}
# Prints one JSON object on the last line: {"verdict":"pass"} or
# {"verdict":"reject","reason":"..."}.
# Bounded like the other review adapters: the prompt tells the reviewer that
# the touched paths are what the change is expected to touch (not a
# prohibition; an outside edit must be justified by the task) and that it may
# read the diff, those files, the files they touch and their callers and tests
# only as far as needed to decide, and the run is capped
# by ORCH_REVIEW_MAXTOKENS (when set; else scaled with the patch under review
# by the shared helper in _scrub.sh: min(600000, max(120000, 240 * changed lines
# in 'git diff <base>'))) / ORCH_REVIEW_TIMELIMIT (default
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
elif isinstance(result, dict):
    tail = result.get("output_tail")
    tail = tail[-2000:] if isinstance(tail, str) else ""
    reason = result.get("reason")
    print("The acceptance check already ran on this exact tree and FAILED (exit %s)%s."
          % (result.get("code"), ": " + reason if isinstance(reason, str) and reason else ""))
    if spec.get("acceptance_inconclusive"):
        print("That failure is INCONCLUSIVE (%s): the acceptance ran on a reviewer that does "
              "not satisfy the task's pin, so it is not a reject here - judge by reading the "
              "diff and say so in the verdict." % spec.get("acceptance_inconclusive_reason"))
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
# the outside-paths rule (expected, not prohibited; justified or unrelated),
# the read scope (diff, declared files, what they touch, callers/tests, only as
# far as needed to decide), and the pin notes on an arch/tags mismatch.
SCOPE_LINES="$(python3 -I - "$SPEC" <<'PY'
import json
import os
import sys

spec = json.load(open(sys.argv[1]))
lines = []
all_paths = (spec.get("paths") or "").split()
paths = all_paths[:40]
if paths:
    head = "Touched paths (the change is expected to touch these):"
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
    lines.append("The touched paths are what the change is expected to touch, not a "
                 "prohibition: an edit outside them is allowed but must be justified by the "
                 "task, and is grounds for a reject only when it is unrelated to the task.")
    lines.append("You may read the diff, the touched paths and the files they touch, and "
                 "their callers and tests, only as far as you need to decide - then stop. "
                 "Do not explore the rest of the repo.")
else:
    lines.append("No touched paths were declared: read the diff and what it touches, and "
                 "its callers and tests, only as far as you need to decide - then stop. "
                 "Do not explore the rest of the repo.")
pin = spec.get("arch_pin")
if isinstance(pin, dict) and pin.get("require_arch"):
    lines.append("NOTE: the acceptance result was produced on %s for a task pinned to %s, "
                 "so a pass is not evidence about that arch and a local failure is not a "
                 "reject here - judge by reading and say so in the verdict."
                 % (pin.get("runner_arch") or "an unknown arch", pin["require_arch"]))
tpin = spec.get("tags_pin")
if isinstance(tpin, dict) and tpin.get("require_tags"):
    lines.append("NOTE: the acceptance result was produced on a runner with tags [%s] that "
                 "do not cover the task's required tags [%s], so it is inconclusive here - "
                 "judge by reading and say so in the verdict."
                 % (", ".join(tpin.get("runner_tags") or []) or "none",
                    ", ".join(tpin["require_tags"])))
print("\n".join(lines))
PY
)"
# Bounded review: a hard token cap and a tighter time cap, both overridable by
# env, in this order: ORCH_REVIEW_TIMELIMIT -> ORCH_VIBE_TIMELIMIT ->
# ORCH_WORK_LIMIT capped at 600 -> 600 s (the runner sets
# ORCH_REVIEW_TIMELIMIT to at most 600s for review leases).
# The token cap scales with the patch under review: ORCH_REVIEW_MAXTOKENS wins
# outright when set, else the shared helper in _scrub.sh computes the budget
# from the changed lines in the diff this adapter builds ('git diff $BASE').
PATCH_LINES="$(review_patch_lines "$BASE")"
MAXTOKENS="$(review_token_budget "$PATCH_LINES")"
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
${ACCEPTANCE_LINES}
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
    review_token_cap_line "$MAXTOKENS" "$PATCH_LINES" >&2
fi
exit "$code"
