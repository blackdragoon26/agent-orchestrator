#!/usr/bin/env bash
# The whole loop on one machine, in a throwaway folder, with stand-in agents
# instead of real models: submit, work, check, review, apply.
set -euo pipefail
umask 077
here=$(cd "$(dirname "$0")" && pwd)
demo=$(mktemp -d "${TMPDIR:-/tmp}/fleet-demo.XXXXXX")
server=
trap '{ [ -z "$server" ] || kill "$server" || :; } 2>/dev/null; rm -rf "$demo"' EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
say() { printf '\n== %s\n' "$*"; }

say "a small repo, tokens, two runners and two stand-in agents"
# Nothing here touches your own git settings, repo or fleet. In a git hook GIT_DIR
# is set, and every git command below would use that repo.
unset $(git rev-parse --local-env-vars) "${!FLEET_@}"
export GIT_CONFIG_GLOBAL="$demo/gitconfig" FLEET_QUEUE_APPLIED_LEDGER="$demo/applied.json"
export FLEET_CLIENT_CONFIG="$demo/client.json"
printf '[user]\n\tname = demo\n\temail = demo@example.com\n' > "$demo/gitconfig"
git init -q -b main "$demo/repo"
echo hello > "$demo/repo/hello.txt"
git -C "$demo/repo" add -A
git -C "$demo/repo" commit -q -m first
git clone -q --bare "$demo/repo" "$demo/origin.git"
git -C "$demo/repo" remote add origin "$demo/origin.git"
git -C "$demo/repo" fetch -q origin
port=$(python3 - "$demo" "$here" <<'PY'
import hashlib, json, os, secrets, socket, sys
demo, here = sys.argv[1:]
hashes = {}
for name in ("submit", "a", "b"):
    token = secrets.token_hex(32)
    hashes[name] = hashlib.sha256(token.encode()).hexdigest()
    with open(os.path.join(demo, name + ".token"), "w") as handle:
        handle.write(token)
files = {
    # the queue keeps only hashes of the tokens
    "tokens.json": {"submit": [hashes["submit"]], "actions": [],
                    "runners": {"a": hashes["a"], "b": hashes["b"]}},
    "projects.json": {"projects": [{"name": "repo", "path": demo + "/repo",
                                    "test": "test -f FLEET_STUB.txt"}]},
    "workers.json": {"workers": [
        {"name": name, "enabled": True, "worker": here + "/workers/stub_worker.sh",
         "review": here + "/workers/stub_review.sh"} for name in ("one", "two")]}}
for name, doc in files.items():
    with open(os.path.join(demo, name), "w") as handle:
        json.dump(doc, handle)
with socket.socket() as probe:
    probe.bind(("127.0.0.1", 0))
    print(probe.getsockname()[1])
PY
)

say "the queue server"
export FLEET_QUEUE_URL="http://127.0.0.1:$port" FLEET_QUEUE_TOKEN="$demo/submit.token"
export FLEET_QUEUE_PROJECTS="$demo/projects.json" FLEET_CONFIG="$demo/workers.json"
python3 "$here/queue_server.py" --host 127.0.0.1 --port "$port" --home "$demo/queue" \
    --tokens "$demo/tokens.json" > "$demo/server.log" 2>&1 &
server=$!
for _ in $(seq 100); do
    grep -q listening "$demo/server.log" && break
    kill -0 "$server" 2>/dev/null || { cat "$demo/server.log" >&2; exit 1; }
    sleep 0.1
done

say "submit a task"
"$here/bin/fleet" submit --repo "$demo/repo" --id demo --task "Add a line" \
    --acceptance "test -f FLEET_STUB.txt"

say "runner a does the work, runner b runs the check and the review"
for name in a b; do
    python3 "$here/runner.py" --once --queue "$FLEET_QUEUE_URL" \
        --token-file "$demo/$name.token" --providers one,two \
        --projects "$demo/projects.json" --home "$demo/runner-$name"
done
"$here/bin/fleet" status --id demo

say "apply the reviewed patch: it is staged, the commit is yours"
"$here/bin/fleet" apply demo
git -C "$demo/repo" --no-pager diff --cached
