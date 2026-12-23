# The prompt every review adapter hands its reviewer, built once here so the
# adapters cannot drift apart. Source it after _scrub.sh, then:
#     PROMPT="$(review_prompt "$SPEC")"
# where $SPEC is the review_input.json the runner wrote:
#   {task, acceptance, paths, base, changed_files,
#    optionally acceptance_result {"code": 0, "output_tail": "...",
#    "first_failure": "..." when only a second run passed},
#    optionally arch_pin {"require_arch": ..., "runner_arch": ...},
#    optionally tags_pin {"require_tags": [...], "runner_tags": [...]}}
#
# The reviewer is a strict, skeptical judge of the candidate tree it is standing
# in: it reads the whole diff, tests too, and what the diff touches, says which
# changed files it did not read, decides, and prints one JSON
# verdict as the final line. It is told never to run tests (the runner runs
# them), never to explore the rest of the repo, and that the declared paths are
# what the change is expected to touch -- not a prohibition.
#
# Everything the spec carries is untrusted text: it only ever moves through
# variables (never eval), so it reaches the prompt literally and is never
# executed.
review_prompt() {
    local spec="$1"
    [[ "$spec" = /* ]] || spec="$PWD/$spec"
    python3 -I - "$spec" <<'PY'
import json
import os
import re
import sys

spec_path = sys.argv[1]
try:
    with open(spec_path, "r", encoding="utf-8") as handle:
        spec = json.load(handle)
except (OSError, UnicodeDecodeError, ValueError):
    spec = {}
if not isinstance(spec, dict):
    spec = {}

task = spec.get("task") or ""
acceptance = spec.get("acceptance") or ""
base = spec.get("base") or ""

lines = ["You are a strict, skeptical code reviewer. The working tree has the "
         "candidate change already applied.",
         "Task that was requested:",
         str(task)]

if str(acceptance).strip():
    lines.append("Acceptance: " + str(acceptance))
else:
    lines.append("No acceptance check was given.")

result = spec.get("acceptance_result")
if isinstance(result, dict):
    tail = result.get("output_tail")
    tail = tail[-2000:] if isinstance(tail, str) else ""
    if result.get("code") == 0:
        lines.append("The acceptance check already ran on this exact tree and "
                     "PASSED (exit 0).")
        lines.append("Command: " + str(acceptance))
        lines.append("Output (last lines):")
        lines.append(tail)
        first = result.get("first_failure")
        if isinstance(first, str) and first:
            lines.append("But its FIRST run on this same tree failed, and only the "
                         "second passed. If the change adds, edits or could cause what "
                         "failed there, reject it. The first failure:")
            lines.append(first[-2000:])
    else:
        reason = result.get("reason")
        lines.append("The acceptance check already ran on this exact tree and "
                     "FAILED (exit %s)%s."
                     % (result.get("code"),
                        ": " + reason if isinstance(reason, str) and reason else ""))
        if spec.get("acceptance_inconclusive"):
            lines.append("That failure is INCONCLUSIVE (%s): the acceptance ran "
                         "on a reviewer that does not satisfy the task's pin, so "
                         "it is not a reject here - judge by reading the diff and "
                         "say so in the verdict."
                         % spec.get("acceptance_inconclusive_reason"))
        lines.append("Command: " + str(acceptance))
        lines.append("Output (last lines):")
        lines.append(tail)

all_paths = str(spec.get("paths") or "").split()
paths = all_paths[:40]
if paths:
    head = "Touched paths (the change is expected to touch these):"
    if len(all_paths) > 40:
        head = "Touched paths (first 40 of %d):" % len(all_paths)
    lines.append(head + " " + " ".join(paths))
    tests = []
    for path in paths:
        name = os.path.basename(path)
        if name.endswith(".py") and not name.startswith("test_"):
            stem = name[:-3]
            folder = os.path.dirname(path)
            for candidate in (os.path.join(folder, "test_%s.py" % stem),
                              os.path.join("tests", "test_%s.py" % stem),
                              "test_%s.py" % stem):
                if os.path.isfile(candidate):
                    tests.append(candidate)
                    break
    if tests:
        lines.append("When a touched file is a module you may also read its own "
                     "test file: " + " ".join(sorted(set(tests))))
    lines.append("The touched paths are what the change is expected to touch, "
                 "not a prohibition: an edit outside them is allowed but must be "
                 "justified by the task, and is grounds for a reject only when it "
                 "is unrelated to the task.")
    lines.append("Around the change you may read the touched paths, the files they "
                 "touch, and their callers and tests, only as far as you need to "
                 "decide - then stop. Do not explore the rest of the repo.")
else:
    lines.append("No touched paths were declared: around the change read what it "
                 "touches, and its callers and tests, only as far as you need to "
                 "decide - then stop. Do not explore the rest of the repo.")

pin = spec.get("arch_pin")
if isinstance(pin, dict) and pin.get("require_arch"):
    lines.append("NOTE: the acceptance result was produced on %s for a task "
                 "pinned to %s, so a pass is not evidence about that arch and a "
                 "local failure is not a reject here - judge by reading and say "
                 "so in the verdict."
                 % (pin.get("runner_arch") or "an unknown arch",
                    pin["require_arch"]))
tpin = spec.get("tags_pin")
if isinstance(tpin, dict) and tpin.get("require_tags"):
    lines.append("NOTE: the acceptance result was produced on a runner with tags "
                 "[%s] that do not cover the task's required tags [%s], so it is "
                 "inconclusive here - judge by reading and say so in the verdict."
                 % (", ".join(tpin.get("runner_tags") or []) or "none",
                    ", ".join(tpin["require_tags"])))

lines.append("The runner runs acceptance tests itself and gives you the result, "
             "do not try to run tests.")
lines.append("See exactly what changed with: git diff %s" % base)
changed = [str(path) for path in spec.get("changed_files") or []]
if changed:
    # A file name is the worker's text: quoted when it is more than plain.
    names = [path if re.fullmatch(r"[\w./+@-]+", path, re.ASCII) else json.dumps(path)
             for path in changed[:200]]
    if len(changed) > 200:
        names.append("and %d more, see: git diff --name-only %s"
                     % (len(changed) - 200, base))
    lines.append("Changed files (%d): %s" % (len(changed), " ".join(names)))
lines.append("Read the change to every changed file completely, tests too. When "
             "the output is cut, go on file by file: git diff %s -- <file>. For each "
             "new or edited test ask whether it would fail without the change. Name "
             "every changed file you did not read completely in the reason, also when "
             "you pass." % base)
lines.append("Do not run the tests, the acceptance command or any other test "
             "command yourself: test commands are denied here. Judge the change "
             "by reading it.")
lines.append("Pass only if the change correctly and minimally does the task with "
             "no obvious bug, scope creep, or slop. Reject otherwise, with a short "
             "concrete reason.")
lines.append("Output ONLY one JSON object as the final line, nothing after it:")
lines.append('{"verdict":"pass"}  or  {"verdict":"pass","reason":"not read: <files>"}  or  {"verdict":"reject","reason":"<short reason>"}')

sys.stdout.write("\n".join(lines))
PY
}
