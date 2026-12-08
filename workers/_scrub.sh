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
