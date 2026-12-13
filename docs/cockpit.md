# Cockpit server

The server half of the cockpit: the fleet TUI talks to `cockpit_server.py` over
HTTP to list/create **projects** and to run **conversations** — each conversation
is a real Vibe session on the machine that runs this server, resumed by session
id for every message. Python 3.10 standard library only; every piece is a new
module next to `fleet.py`, which it does not import or change.

| File | Role |
|---|---|
| `cockpit_server.py` | argparse CLI + threaded HTTP server (stdlib `http.server`), routes, git clone/init, queue registration |
| `fleet_cockpit_store.py` | on-disk state: projects, conversations, message transcripts (atomic writes, 0700 dirs / 0600 files) |
| `fleet_cockpit_vibe.py` | the vibe subprocess wrapper: create/resume one session per conversation, argv builder, JSON parsing, timeouts |
| `fleet_cockpit_client.py` | `CockpitClient`, the client the TUI imports (urllib, same conventions as `queue_client.py`) |
| `test_cockpit_*.py` | unittest suites, no network, temp dirs only |

## Threat model

The server is a remote-execution channel: every conversation turn runs the
vibe CLI on this machine. Bearer tokens (sha256 digests in a 0600 `tokens.json`)
are the only auth and travel solely in the `Authorization` header — never in a
query string, body or log line. State under `--home` is 0700/0600. Prompts are
user input, so the vibe argv is always a list, stdin is `/dev/null`, the process
runs in its own session and our timeout kills the whole process group. Remote
clones only ever target `--allowed-remotes` prefixes over https, and git runs
with `GIT_*` scrubbed and `GIT_TERMINAL_PROMPT=0`. Error bodies never echo
request data and never contain a token.

## State layout

```
<home>/                     0700   (default ~/.fleet-cockpit)
  tokens.json               0600   {"chat": [sha256...], "actions": [sha256...]}
  projects.json             0600   {"projects": [{name, repo, url, kind, created}]}
  conversations.json        0600   {"conversations": [{id, project, title, session_id,
                                                        created, last_activity, message_count}]}
  conversations/<id>.jsonl  0600   one message per line, fsync'd append:
                                   {role, text, ts, stopped, usage}
  turns/<conv-id>/<n>/      0700   vibe --output-dir per turn (export.json with usage)
<projects-root>/            0700   (default ~/cockpit-projects) one work tree per project
```

Writes to the two index files are atomic (tmp file + fsync + `os.replace`),
transcript lines are appended with `fsync`, and corrupt JSON raises instead of
being silently emptied. On first start, when `projects.json` is absent, it is
seeded from `--runner-projects` (`{"projects": [{"name", "path"}]}`, the
runner's file) so the sidebar is not empty on day one; new local projects are
appended back to that file (mode preserved) because the runner reloads it on
every lease.

## HTTP API

Auth: `Authorization: Bearer <token>` only. Roles `chat` and `actions` may call
every endpoint below. Status discipline: 401 unknown/missing token, 403 known
token without the role, 404 unknown path, 405 wrong method, 400 bad JSON/keys,
409 conflict or busy, 413 body over 1 MiB, 500 internal (message never leaks a
secret).

| method | path | body | reply |
|---|---|---|---|
| GET | `/v1/health` | — | `{"ok": true, "version": 1}` |
| GET | `/v1/projects` | — | `{"projects": [...]}` |
| POST | `/v1/projects` | `{"name", "url": str\|null}` | `{"project": {...}}` 201 (200 when the same name+url exists) |
| GET | `/v1/conversations?project=NAME` | — | `{"conversations": [...]}` |
| POST | `/v1/conversations` | `{"project", "message": str\|null}` | `{"conversation", "reply": message\|null}` 201 |
| GET | `/v1/conversations/{id}` | — | `{"conversation", "messages": [...], "tasks": []}` |
| POST | `/v1/conversations/{id}/messages` | `{"text"}` | `{"message", "conversation"}` (409 `{"error": "busy"}` while a turn is held) |

Shapes:

```
project      {name, repo, url|null, kind: "remote"|"local", ready: bool, conversations: int}
conversation {id, project, title, created, last_activity, message_count}
message      {role: "user"|"assistant"|"system", text, ts, stopped: bool,
              usage: {input_tokens, output_tokens, total_tokens}|null}
```

`created`, `last_activity`, `ts` are epoch seconds (UTC). `tasks` stays empty in
this step. Unknown body keys are a 400 (equal-key-set check); a message text
longer than 20000 characters is a 400.

`POST /v1/projects` with a url clones `git clone --quiet -- <url>
<projects-root>/<name>` (only after the url passes the same shape rules as
`runner.is_valid_remote_url` **and** starts with a prefix from
`--allowed-remotes`), then registers the project on the queue
(`POST /v1/projects {"name", "url"}` with the submit token; a 409 there removes
the clone and returns 409; an unreachable queue only logs a warning and the
project is kept locally with `"registered": false`). With `"url": null` it runs
`git init -b main`, writes `README.md` and `.gitignore`, makes one commit with
`--git-identity`, and appends `{"name", "path"}` to the runner projects file —
never a push, never `gh`. `ready` means the repo path exists, is a git work
tree and has at least one commit.

## Running it

```sh
python3 cockpit_server.py --host 100.64.0.1 --port 8788 --home ~/.fleet-cockpit \
  --tokens ~/.fleet-cockpit/tokens.json \
  --queue http://queue:8787 --queue-submit-token ~/.fleet-cockpit/queue-submit.token \
  --queue-actions-token ~/.fleet-cockpit/queue-actions.token \
  --vibe-home ~/.vibe-cockpit --vibe-cmd vibe --model mistral-large-4 \
  --projects-root ~/cockpit-projects --runner-projects ~/.fleet-runner/projects.json \
  --allowed-remotes ~/.fleet-runner/allowed_remotes.json \
  --git-identity 'blackdragoon26 <sankalp.jha9643@gmail.com>' \
  --max-turns 6 --max-tokens 60000 --time-limit 180 --turn-timeout 300
```

`--host` refuses wildcard/unresolvable addresses. `--tokens` must be 0600-ish
with `[0-9a-f]{64}` digests. `--queue-submit-token` / `--queue-actions-token`
may be unset or nonexistent (registration is then skipped with a warning; the
actions token is accepted and stored but unused in this step and never logged).
If `--vibe-home` is missing the server logs one line and still serves; the first
turn then fails loudly. `python3 cockpit_server.py --help` documents every flag.

### systemd user unit

```ini
# ~/.config/systemd/user/fleet-cockpit.service
[Unit]
Description=Fleet cockpit server (projects + vibe conversations over HTTP)
After=network-online.target

[Service]
Type=simple
ExecStart=%h/fleet-runner/cockpit_server.py \
  --host 100.64.0.1 --port 8788 \
  --home %h/.fleet-cockpit --tokens %h/.fleet-cockpit/tokens.json \
  --queue http://100.64.0.10:8787 --queue-submit-token %h/.fleet-cockpit/queue-submit.token \
  --vibe-home %h/.vibe-cockpit --vibe-cmd vibe --model mistral-large-4 \
  --projects-root %h/cockpit-projects --runner-projects %h/.fleet-runner/projects.json \
  --allowed-remotes %h/.fleet-runner/allowed_remotes.json \
  --git-identity 'blackdragoon26 <sankalp.jha9643@gmail.com>' \
  --max-turns 6 --max-tokens 60000 --time-limit 180 --turn-timeout 300
Restart=on-failure
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full
ReadWritePaths=%h/.fleet-cockpit %h/cockpit-projects %h/.fleet-runner

[Install]
WantedBy=default.target
```

`systemctl --user enable --now fleet-cockpit.service`. `VIBE_HOME` itself is
deploy-side config (created by signing in to vibe once); the unit does not
create or edit it.

## How a turn works

`POST /v1/conversations` (with a message) or `POST .../messages` runs one vibe
turn under a per-conversation lock (a second concurrent POST for the same id
gets 409 `busy` immediately; different conversations run in parallel):

- create: `vibe -p <prompt> --session-id <uuid> --workdir <repo> --model <alias>
  --output json --output-dir <home>/turns/<conv>/<n> --max-turns N
  --max-tokens N --time-limit N --auto-approve`
- resume: `vibe -p <prompt> --resume <uuid> --output json --output-dir <dir>
  --max-turns N --max-tokens N --time-limit N` (no `--workdir`/`--model` again)

with `VIBE_HOME=<--vibe-home>`, cwd = the project repo, stdin `/dev/null`,
`start_new_session=True`. The first message of a conversation is sent as
`<preamble>\n\n<user text>` — the preamble (at most ~15 lines: project name,
absolute repo path, branch, sorted top-level entry names capped at 40, one line
about the fleet queue; never file contents) is built by `cockpit_server` and is
never shown back: the stored user message is exactly what the caller sent.
The reply is the joined text of the last `type == "message"`,
`role == "assistant"` entry of vibe's JSON-array stdout; usage comes from
`<output-dir>/export.json` when present.

Failure handling: exit 3 / SIGTERM / SIGINT records a `stopped: true` message
with the last stderr line (`"stopped: <reason>"`) and answers 200; exit 1 with
empty stdout answers 500 with the stderr tail and stores nothing; our own
`--turn-timeout` kills the process group and stores `stopped: true`
`"stopped: timeout"`; a `Tool call denied:` stderr line is not an error;
stdout that is not a JSON array answers 500 `{"error": "vibe output unreadable"}`
with the raw tail kept in the server log only.

## Tests

```sh
python3 -m unittest test_cockpit_store test_cockpit_vibe test_cockpit_server test_cockpit_client -v
python3 -m unittest discover -q
```

The suites need no network and no textual: the queue is a fake HTTP server
in-process (or an injected fake), `--vibe-cmd` points at a stub script the
tests write into a `tempfile.mkdtemp()`, git "clones" of the allowed prefixes
stay on disk via a `url.<dir>.insteadOf` rule in the server's HOME, and only
temp dirs are read or written — never the real `~/.fleet-cockpit`, `~/.vibe*`
or `~/.fleet-client`. Runtime is a few seconds with no sleeps longer than
0.2 s.
