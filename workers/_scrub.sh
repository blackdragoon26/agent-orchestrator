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

# --- runaway safety guard ---------------------------------------------------
# ONE hidden guard bounds every worker and review run: the tokens and the
# wall-clock seconds a single attempt may spend in total, across as many Vibe
# chunks as it takes. The small per-review token caps (120000 / 240 per line /
# 600000) and the 600 s review time cap are gone; this is the only limit left
# and it sits high enough that a normal task never reaches it.
#     ORCH_RUNAWAY_TOKENS  (default 2000000 tokens)
#     ORCH_RUNAWAY_SECONDS (default 1800 seconds)
# Both are env vars (tests use small values). Anything that is not a positive
# integer means the default: an adapter never runs uncapped by accident.
# The numbers live once, in _vibe_loop.py; these helpers only ask it.
VIBE_LOOP="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/_vibe_loop.py"

runaway_guard() {
    # Prints "<tokens> <seconds>": the guard of this run.
    python3 -I "$VIBE_LOOP" guard 2>/dev/null || printf '2000000 1800\n'
}

runaway_tokens() {
    local tokens seconds
    read -r tokens seconds <<< "$(runaway_guard)"
    printf '%s\n' "$tokens"
}

runaway_seconds() {
    local tokens seconds
    read -r tokens seconds <<< "$(runaway_guard)"
    printf '%s\n' "$seconds"
}

time_limit() {
    # The wall clock of one adapter run. Each argument is an explicit override
    # in priority order; with none, the guard's seconds, never more than the
    # lease's ORCH_WORK_LIMIT when the runner set one (its own kill has that
    # margin). Prints the number of seconds.
    local override limit
    for override in "$@"; do
        if [[ "$override" =~ ^[1-9][0-9]*$ ]]; then
            printf '%s\n' "$override"
            return 0
        fi
    done
    limit="$(runaway_seconds)"
    if [[ "${ORCH_WORK_LIMIT:-}" =~ ^[1-9][0-9]*$ ]] && (( ORCH_WORK_LIMIT < limit )); then
        limit="$ORCH_WORK_LIMIT"
    fi
    printf '%s\n' "$limit"
}
