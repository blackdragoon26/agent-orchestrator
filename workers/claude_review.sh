#!/usr/bin/env bash
# Review adapter: Claude Code judges the integrated result -- the CRITIC only.
#   $1 = worktree dir, $2 = review_input.json (see workers/_review_prompt.sh
#         for every field and for the prompt itself, which every review
#         adapter shares)
# Claude never writes code here: it has no worker adapter in the registry
# (config/workers.json marks it review-only), and this script runs it with a
# read-only tool set -- Read, Grep, Glob and the read-only git commands are
# allowed, every edit/write/commit/push tool is denied, and --permission-prompts
# none (a real flag on Claude Code 2.1.339: "host", the SDK host or
# --permission-prompt-tool, or "none": anything that would prompt is denied)
# means anything else that would ask for permission is denied instead of waiting
# for a human who is not there. Its edits, if any slipped through, land
# in the throwaway review worktree the runner discards; only the JSON verdict on
# stdout is used.
# Bounded by the shared runaway guard's wall clock (an explicit
# ORCH_REVIEW_TIMELIMIT or ORCH_VIBE_TIMELIMIT, else ORCH_RUNAWAY_SECONDS,
# default 1800 s), never by a token cap: a big patch is read whole. There is no
# --max-turns on this CLI, so the guard's clock is the one limit.
# ORCH_MODEL / ORCH_EFFORT are the critic role's model and effort, set by the
# runner from the task's settings (sonnet / medium when nobody says).
set -u
# Claude's own credentials are the one thing _scrub.sh strips that this adapter
# genuinely needs: they are copied aside as plain shell variables, so the
# scrubbed environment (and every command substitution that builds the prompt)
# runs without them, and they are exported again only for the claude child --
# nothing else in this script ever sees them in its environment.
CLAUDE_KEY="${ANTHROPIC_API_KEY:-}"
CLAUDE_TOKEN="${CLAUDE_CODE_OAUTH_TOKEN:-}"
source "$(dirname -- "${BASH_SOURCE[0]}")/_scrub.sh" || exit 3
source "$(dirname -- "${BASH_SOURCE[0]}")/_review_prompt.sh" || exit 3
WT="$1"; SPEC="$2"
[[ "$SPEC" = /* ]] || SPEC="$PWD/$SPEC"
CDPATH= cd -- "$WT" || exit 3
PROMPT="$(review_prompt "$SPEC")" || exit 3
[ -n "$CLAUDE_KEY" ] && export ANTHROPIC_API_KEY="$CLAUDE_KEY"
[ -n "$CLAUDE_TOKEN" ] && export CLAUDE_CODE_OAUTH_TOKEN="$CLAUDE_TOKEN"
unset CLAUDE_KEY CLAUDE_TOKEN
LIMIT="$(time_limit "${ORCH_REVIEW_TIMELIMIT:-}" "${ORCH_VIBE_TIMELIMIT:-}")"
MODEL="${ORCH_MODEL:-${ORCH_CLAUDE_MODEL:-sonnet}}"
EFFORT="${ORCH_EFFORT:-${ORCH_CLAUDE_EFFORT:-medium}}"
ARGS=(-p "$PROMPT"
      --output-format text
      --permission-prompts none
      --allowedTools "Read" "Grep" "Glob" "Bash(git diff:*)" "Bash(git log:*)" "Bash(git show:*)"
      --disallowedTools "Edit" "Write" "NotebookEdit" "WebFetch" "Bash(git commit:*)" "Bash(git push:*)"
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
