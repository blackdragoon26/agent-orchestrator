#!/usr/bin/env bash
# Review adapter: Mistral Vibe judges the integrated result. Runs inside the
# throwaway review worktree (candidate already applied), so any edits it makes
# are discarded; only its JSON verdict on stdout is used.
#   $1 = worktree dir, $2 = review_input.json {task, acceptance, paths, base,
#         optionally acceptance_result {"code": 0, "output_tail": "..."},
#         optionally arch_pin {"require_arch": ..., "runner_arch": ...}}
# The review is bounded in what it reads, not in tokens: the prompt tells the
# reviewer that the touched paths are what the change is expected to touch (not
# a prohibition; an outside edit must be justified by the task) and that it may
# read the diff, those files, the files they touch and their callers and tests
# only as far as needed to decide. The run itself is driven by
# workers/_vibe_loop.py under the one shared runaway guard
# (ORCH_RUNAWAY_TOKENS / ORCH_RUNAWAY_SECONDS, 2000000 tokens / 1800 s): a
# chunk that stops on a turn or token limit is continued silently in the same
# session, so the reviewer is told to finish its verdict instead of dying on a
# small cap. The wall clock is the guard's seconds (ORCH_RUNAWAY_SECONDS,
# default 1800), an explicit ORCH_REVIEW_TIMELIMIT or ORCH_VIBE_TIMELIMIT wins,
# and the lease's ORCH_WORK_LIMIT is the ceiling: never a 600 s cap.
set -u
source "$(dirname -- "${BASH_SOURCE[0]}")/_scrub.sh" || exit 3
source "$(dirname -- "${BASH_SOURCE[0]}")/_vibe_model.sh" || exit 3
WT="$1"; SPEC="$2"
[[ "$SPEC" = /* ]] || SPEC="$PWD/$SPEC"
CDPATH= cd -- "$WT" || exit 3
get() { python3 -I -c 'import json,sys;print(json.load(open(sys.argv[1])).get(sys.argv[2]) or "")' "$SPEC" "$1"; }
TASK="$(get task)"; ACC="$(get acceptance)"; BASE="$(get base)"
# Acceptance status lines for the prompt, read from the spec with python3 -I.
# The acceptance output is untrusted text: it only ever moves through variables
# (never eval), so it reaches the prompt literally and is never executed. The
# trailing sentinel stops command substitution from eating the tail's own
# trailing newlines.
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
PROMPT="You are a strict, skeptical code reviewer. The working tree has the candidate change already applied.
Task that was requested:
${TASK}
${ACCEPTANCE_LINES}
${SCOPE_LINES}
See exactly what changed with: git diff ${BASE}
Do not run the tests, the acceptance command or any other test command yourself: test commands are denied here. Judge the change by reading it.
The runner runs acceptance tests itself and gives you the result, do not try to run tests.
Pass only if the change correctly and minimally does the task with no obvious bug, scope creep, or slop. Reject otherwise with a short concrete reason.
Output ONLY one JSON object as the final line, nothing after it:
{\"verdict\":\"pass\"}  or  {\"verdict\":\"reject\",\"reason\":\"<short reason>\"}"
# The one guard bounds this review: its wall clock is the guard's seconds
# (ORCH_RUNAWAY_SECONDS, default 1800), an explicit ORCH_REVIEW_TIMELIMIT or
# ORCH_VIBE_TIMELIMIT wins, and the lease's ORCH_WORK_LIMIT is the ceiling when
# the runner set one. _vibe_loop.py owns the chunking, the remaining budgets and
# the plain-words guard line; the reviewer's stdout (its JSON verdict) is
# forwarded verbatim.
run_vibe python3 -I "$VIBE_LOOP" --vibe vibe --workdir "$PWD" \
    --prompt "$PROMPT" --trust --auto-approve \
    --model "${ORCH_VIBE_MODEL:-}" --max-price "${ORCH_VIBE_MAXPRICE:-}" \
    --guard-tokens "$(runaway_tokens)" \
    --guard-seconds "$(time_limit "${ORCH_REVIEW_TIMELIMIT:-}" "${ORCH_VIBE_TIMELIMIT:-}")"
