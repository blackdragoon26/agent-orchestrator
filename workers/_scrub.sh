# Keep unrelated account and machine credentials out of model workers' environment.
unset -v "${!GIT_@}" SSH_AUTH_SOCK SSH_AGENT_PID SSH_ASKPASS \
    GH_TOKEN GITHUB_TOKEN GH_ENTERPRISE_TOKEN GITHUB_ENTERPRISE_TOKEN GITLAB_TOKEN \
    AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN NPM_TOKEN NODE_AUTH_TOKEN \
    PYPI_TOKEN TWINE_PASSWORD HF_TOKEN DOCKER_AUTH_CONFIG FLEET_TOKEN FLEET_NTFY_URL \
    ANTHROPIC_API_KEY CLAUDE_CODE_OAUTH_TOKEN
export GIT_TERMINAL_PROMPT=0

run_worker() {
    # Bash can pass through environment names it cannot address with unset.
    exec python3 -I -S -c '
import os
import sys

env = {name: value for name, value in os.environb.items() if not name.startswith(b"GIT_")}
env[b"GIT_TERMINAL_PROMPT"] = b"0"
argv = sys.argv[1:]
try:
    os.execvpe(argv[0], argv, env)
except OSError as error:
    print(f"{argv[0]}: {error.strerror}", file=sys.stderr)
    sys.exit(127 if isinstance(error, FileNotFoundError) else 126)
' "$@" </dev/null
}

# --- review token cap -------------------------------------------------------
# The review token cap scales with the patch under review, so a big patch gets
# a big budget and a small one the floor. ORCH_REVIEW_MAXTOKENS, when set,
# wins outright (no scaling). Otherwise the budget is computed from the patch
# size the review already has: the number of changed lines (insertions +
# deletions) in the diff the adapter builds, 'git diff <base>' in the review
# worktree:
#     budget = min(HARD_MAX, max(BASE, PERLINE * lines))
#     BASE = 120000, PERLINE = 240, HARD_MAX = 600000
# so 500 lines -> 120000, 1000 -> 240000, 2000 -> 480000, 2500+ -> 600000.
# Every review adapter gets the cap through these helpers, not its own copy of
# the arithmetic.
REVIEW_TOKEN_BASE=120000
REVIEW_TOKEN_PERLINE=240
REVIEW_TOKEN_HARD_MAX=600000

review_patch_lines() {
    # $1 = base sha; run this inside the review worktree. Prints the number of
    # changed lines in 'git diff <base>' (the diff the adapter builds);
    # 0 when there is no repo, no base or no diff.
    git diff --numstat --no-renames "$1" 2>/dev/null \
        | awk '{ s += $1 + $2 } END { print s + 0 }'
}

review_token_budget() {
    # $1 = changed lines of the patch under review. Prints the token budget:
    # ORCH_REVIEW_MAXTOKENS when it is a positive integer, else
    # min(HARD_MAX, max(BASE, PERLINE * lines)).
    if [[ "${ORCH_REVIEW_MAXTOKENS:-}" =~ ^[1-9][0-9]*$ ]]; then
        printf '%s\n' "$ORCH_REVIEW_MAXTOKENS"
        return 0
    fi
    local lines="${1:-0}"
    if [[ ! "$lines" =~ ^[0-9]+$ ]]; then
        lines=0
    fi
    local budget=$(( REVIEW_TOKEN_PERLINE * lines ))
    if (( budget < REVIEW_TOKEN_BASE )); then
        budget=$REVIEW_TOKEN_BASE
    fi
    if (( budget > REVIEW_TOKEN_HARD_MAX )); then
        budget=$REVIEW_TOKEN_HARD_MAX
    fi
    printf '%s\n' "$budget"
}

review_token_cap_line() {
    # $1 = token budget, $2 = changed lines. The one-line cap-hit reason the
    # adapters print on stderr, naming both numbers so the next operator can
    # tell a big patch from a reviewer looping:
    #   review: stopped at token cap 480000 (patch 2000 lines)
    printf 'review: stopped at token cap %s (patch %s lines)\n' "$1" "$2"
}
