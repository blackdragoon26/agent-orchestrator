#!/usr/bin/env bash
# Worker adapter: Claude Code (claude, headless). $1=workdir (git repo), $2=prompt file.
# Edits files in the disposable worktree only. Never commits or pushes; the
# orchestrator captures the patch and enforces excluded paths.
# Bounded by the shared runaway guard's wall clock (ORCH_CLAUDE_TIMELIMIT, else
# ORCH_WORK_LIMIT / ORCH_RUNAWAY_SECONDS, default 1800 s).
# ORCH_MODEL / ORCH_EFFORT are the worker role's model and effort level, set by
# the runner from the task's settings (sonnet / high when nobody says).
set -u
CLAUDE_KEY="${ANTHROPIC_API_KEY:-}"
CLAUDE_TOKEN="${CLAUDE_CODE_OAUTH_TOKEN:-}"
source "$(dirname -- "${BASH_SOURCE[0]}")/_scrub.sh" || exit 3
WORKDIR="$1"; PROMPTFILE="$2"
[[ "$PROMPTFILE" = /* ]] || PROMPTFILE="$PWD/$PROMPTFILE"
CDPATH= cd -- "$WORKDIR" || exit 3
PROMPT="$(cat "$PROMPTFILE")" || exit 3
[ -n "$CLAUDE_KEY" ] && export ANTHROPIC_API_KEY="$CLAUDE_KEY"
[ -n "$CLAUDE_TOKEN" ] && export CLAUDE_CODE_OAUTH_TOKEN="$CLAUDE_TOKEN"
unset CLAUDE_KEY CLAUDE_TOKEN
LIMIT="$(time_limit "${ORCH_CLAUDE_TIMELIMIT:-}")"
MODEL="${ORCH_MODEL:-${ORCH_CLAUDE_MODEL:-sonnet}}"
EFFORT="${ORCH_EFFORT:-${ORCH_CLAUDE_EFFORT:-high}}"
ARGS=(-p "$PROMPT"
      --output-format text
      --permission-mode bypassPermissions
      --permission-prompts none
      --disallowedTools "Bash(git commit:*)" "Bash(git push:*)" "WebFetch"
      --model "$MODEL"
      --effort "$EFFORT")
# `timeout` is GNU coreutils and `gtimeout` is its brew name: stock macOS has
# neither, and a missing timer must cost only the hard kill, never the run
# (exit 127 on the unresolvable command). Run claude directly when both are gone.
if command -v timeout >/dev/null 2>&1; then
    run_worker timeout "$LIMIT" claude "${ARGS[@]}"
elif command -v gtimeout >/dev/null 2>&1; then
    run_worker gtimeout "$LIMIT" claude "${ARGS[@]}"
else
    run_worker claude "${ARGS[@]}"
fi
