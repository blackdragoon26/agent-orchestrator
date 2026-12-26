#!/usr/bin/env bash
# GPU worker: no AI. Runs the command on the task's "gpu-run: <command>" line
# and leaves gpu-result.txt as the only change. $1=worktree $2=promptfile
# A failing command is still a result: its exit code is in the file.
# With FLEET_GPU_SSH set the command runs on that machine instead; exit 75 means
# it went away, and the runner puts the task back in the queue. There a task can also
# ask for a container (docs/gpu-runner.md); its log and wanted files are in gpu-files/.
set -u
agent="${SSH_AUTH_SOCK:-}"
source "$(dirname -- "${BASH_SOURCE[0]}")/_scrub.sh" || exit 3
ROOT="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cmd="$(sed -nE 's/^(Task: )?gpu-run:[[:blank:]]*//p' "$2" | head -n 1)"
if [[ -z "$cmd" ]]; then
    echo "the task has no 'gpu-run: <command>' line" >&2
    exit 2
fi
CDPATH= cd -- "$1" || exit 3
base="$(git rev-parse HEAD)" || exit 3
started="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
log="$(mktemp)" || exit 3
files="$(mktemp -d)" || exit 3
trap 'rm -rf "$log" "$files"' EXIT
# As fleet_gpu_linux.parse_task reads them. Only what is shown is cut short.
container=""
if grep -qE '^(Task: )?gpu-(image|dockerfile):[[:blank:]]*[^[:space:]]' "$2"; then container=1; fi
job="$(sed -nE 's/^(Task: )?(gpu-(repo|commit|image|dockerfile|files|mode|privileged):.*)/\2/p' "$2" | head -n 20)"
if [[ -n "${FLEET_GPU_SSH:-}" ]]; then
    SSH_AUTH_SOCK="$agent" FLEET_GPU_OUT="$files" \
        python3 -B "$ROOT/fleet_gpu.py" run-there "$cmd" "$2" >"$log" 2>&1
    code=$?
    if [[ $code -eq 75 ]]; then exit 75; fi
elif [[ -n "$container" ]]; then
    echo "this machine runs no container jobs; add --require-tag linux-container" >"$log"
    code=1
else
    (run_worker bash -c "$cmd") >"$log" 2>&1
    code=$?
fi
# Build output and other leftovers of the run are not part of the result.
git reset -q --hard "$base" && git clean -ffdxq || exit 3
redacted() {
    python3 -I -B -c '
import io, sys
sys.path.insert(0, sys.argv[1])
import redact
text = io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8", errors="replace").read()
sys.stdout.buffer.write((redact.redact(text).rstrip() + "\n").encode("utf-8"))
' "$ROOT"
}
{
    if [[ -n "$job" ]]; then printf '%s\n' "$job"; fi
    printf 'command: %s\nstarted: %s\ngpu: %s\nexit code: %s\n\n' \
        "$cmd" "$started" "${FLEET_GPU:-unknown}" "$code"
    tail -c 20000 "$log"
} | redacted >gpu-result.txt || exit 3
if [[ -n "${FLEET_GPU_SSH:-}" && -n "$container" ]]; then
    rm -rf gpu-files && cp -R "$files" gpu-files || exit 3
    own=log.txt
    while [[ -e "gpu-files/$own" ]]; do own="fleet-$own"; done  # the job may want its log.txt
    tail -c 1000000 "$log" | redacted >"gpu-files/$own" || exit 3
    git add -f gpu-files || exit 3
fi
git add -f gpu-result.txt || exit 3  # also when the repo ignores *.txt
