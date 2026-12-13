#!/usr/bin/env bash
# Review adapter: fresh-context Codex, read-only, judges the INTEGRATED result.
#   $1 = worktree dir (candidate already applied)
#   $2 = review_input.json {task, acceptance, paths, base,
#         optionally arch_pin {"require_arch": ..., "runner_arch": ...}}
# Prints one JSON object on the last line: {"verdict":"pass"} or
# {"verdict":"reject","reason":"..."}.
# Bounded like the other review adapters: the prompt names the touched paths
# and the reviewer reads only the diff and those files, and the run is capped
# by ORCH_REVIEW_MAXTOKENS (default 120000) / ORCH_REVIEW_TIMELIMIT (600s via
# the runner; standalone ORCH_REVIEW_TIMELIMIT / ORCH_WORK_LIMIT apply, else
# 600s). codex has no token/time flags, so the time cap is enforced with
# coreutils timeout when present; a token-cap stop in the output is reported
# on stderr in one line.
set -u
source "$(dirname -- "${BASH_SOURCE[0]}")/_scrub.sh" || exit 3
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
PROMPT="You are a strict, skeptical code reviewer. Do not edit anything.
You are inside the project working tree with the candidate change already applied.
Task that was requested:
${TASK}
Acceptance: ${ACC}
${SCOPE_LINES}
See exactly what changed with: git diff ${BASE}
Pass only if the change correctly and minimally does the task with no obvious bug, scope creep, or slop. Reject otherwise, with a short concrete reason.
Output ONLY one JSON object as the final line, nothing after it:
{\"verdict\":\"pass\"}  or  {\"verdict\":\"reject\",\"reason\":\"<short reason>\"}"
# Bounded review: a hard token cap and a tighter time cap, both overridable by
# env (ORCH_REVIEW_* wins, then ORCH_WORK_LIMIT, else 120000 tokens / 600s).
if [[ "${ORCH_REVIEW_MAXTOKENS:-}" =~ ^[1-9][0-9]*$ ]]; then
    MAXTOKENS="$ORCH_REVIEW_MAXTOKENS"
else
    MAXTOKENS="120000"
fi
if [[ "${ORCH_REVIEW_TIMELIMIT:-}" =~ ^[1-9][0-9]*$ ]]; then
    LIMIT="$ORCH_REVIEW_TIMELIMIT"
elif [[ "${ORCH_WORK_LIMIT:-}" =~ ^[1-9][0-9]*$ ]]; then
    LIMIT="$ORCH_WORK_LIMIT"
else
    LIMIT="600"
fi
ARGS=(exec -c model_reasoning_effort=high -c approval_policy="never" --sandbox read-only "$PROMPT")
# codex has no --max-tokens/--time-limit flags: the time cap is enforced with
# coreutils timeout when available (the runner's lease bound always applies
# as well), and the token cap MAXTOKENS is reported when the run stops on it.
CAPLOG="$(mktemp "${TMPDIR:-/tmp}/codex-review.XXXXXX")"
trap 'rm -f "$CAPLOG"' EXIT
if command -v timeout >/dev/null 2>&1; then
    timeout "$LIMIT" codex "${ARGS[@]}" </dev/null | tee "$CAPLOG"
else
    run_worker codex "${ARGS[@]}" | tee "$CAPLOG"
fi
code="${PIPESTATUS[0]}"
if grep -qiE 'token[_ -]?limit|stopped at token|token cap' "$CAPLOG"; then
    echo "review: stopped at token cap" >&2
fi
exit "$code"
