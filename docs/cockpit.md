# Cockpit server

The server half of the cockpit: the fleet TUI talks to `cockpit_server.py` over
HTTP to list/create **projects** and to run **conversations** — each conversation
is a real Vibe session on the machine that runs this server, resumed by session
id for every message. Python 3.10 standard library only; every piece is a new
module next to `fleet.py`, which it does not import or change.

| File | Role |
|---|---|
| `cockpit_server.py` | argparse CLI + threaded HTTP server (stdlib `http.server`), routes, git clone/init, queue registration, task-action execution |
| `fleet_cockpit_store.py` | on-disk state: projects, conversations, message transcripts (atomic writes, 0700 dirs / 0600 files) |
| `fleet_cockpit_pending.py` | the prepare/confirm pending store: one `threading.Lock`, injectable clock, lazy TTL, cap 64 (stdlib only, unit-tested without a server) |
| `fleet_cockpit_vibe.py` | the vibe subprocess wrapper: create/resume one session per conversation, argv builder, streaming JSONL parsing, live step callbacks, stop classification, timeouts |
| `fleet_cockpit_chat.py` | the turn engine: one user message over many vibe runs, the single hidden runaway guard, transparent session rollover, the live turn board |
| `fleet_cockpit_admin.py` | the boss conversation's guarded admin: the hard safety rules (in code), the plain-words confirm board, the one executor, and the `fleet-admin` helper script (stdlib only, no server needed to unit-test it) |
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
                                                        created, last_activity, message_count,
                                                        pinned: bool, tasks: [task id, ...],
                                                        user_turns, session_tokens, total_tokens,
                                                        session_generation}]}
  active_turns.json         0600   {"turns": {<conv-id>: {thinking, step, started_at,
                                                            updated, phase}}} — live turns,
                                   rewritten atomically; stale entries dropped on load
  conversations/<id>.jsonl  0600   one message per line, fsync'd append:
                                   {role, text, ts, stopped, usage}
  submit-spool.jsonl        0600   one {"session", "task_id"} line per fleet-submit
                                   call, drained by the turn that owns the session
  submit-spool.jsonl.lock    0600   flock sidecar both writers (fleet-submit append,
                                   server drain) hold around their spool access
  turns/<conv-id>/<n>/      0700   vibe --output-dir per turn (export.json with usage)
<projects-root>/            0700   (default ~/cockpit-projects) one work tree per project
<vibe-home>/bin/fleet-submit 0755  the guarded submit helper, installed by the server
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
409 conflict or busy, 413 body over 1 MiB, 500 a turn that failed, 503 a
provider that cannot serve the turn (the message never leaks a secret).

| method | path | body | reply |
|---|---|---|---|
| GET | `/v1/health` | — | `{"ok": true, "version": 1}` |
| GET | `/v1/projects` | — | `{"projects": [...]}` |
| POST | `/v1/projects` | `{"name", "url": str\|null}` | `{"project": {...}}` 201 (200 when the same name+url exists) |
| GET | `/v1/conversations?project=NAME` | — | `{"conversations": [...]}` — the pinned one first, also under a project filter |
| POST | `/v1/conversations` | `{"project", "message": str\|null, "pinned": bool}` | `{"conversation", "reply": message\|null}` 201 |
| GET | `/v1/conversations/{id}` | — | `{"conversation", "messages": [...], "tasks": [{"id", "status"}], "turn": turn\|null, "usage": usage}` |
| POST | `/v1/conversations/{id}/messages` | `{"text", "async": bool}` (or `?async=1`) | `{"message", "conversation", "usage"}` 200; with `async` → `{"pending": true, "turn", "conversation", "usage"}` 202; 409 `{"error": "busy", "turn": turn\|null}` while a turn is held |
| POST | `/v1/tasks/{id}/action` | `{"action", "note": str\|null}` | `{"pending", "expires_in", "summary"}` 201 |
| POST | `/v1/tasks/{id}/confirm` | `{"pending"}` | `{"ok", "action", "task_id", "result"}` 200; 409 on any mismatch |
| POST | `/v1/tasks/{id}/abort` | `{"pending"}` | `{"ok": true}` 200; 409 on unknown/expired/used |
| GET | `/v1/tasks/{id}/log` | — | `{"log": str, "truncated": bool}` 200; 404 unknown task |
| GET | `/v1/machines` | — | `{"machines": [{"runner", "arch", "online", "paused", "roles", "health", "provider"}]}` |
| POST | `/v1/machines/{runner}/action` | `{"action": "pause"\|"resume"}` | `{"pending", "expires_in", "summary"}` 201 |
| POST | `/v1/machines/{runner}/confirm` | `{"pending"}` | `{"ok", "runner", "paused", "changed", "action"}` 200; 409 on any mismatch; 404 unknown runner |
| POST | `/v1/machines/{runner}/abort` | `{"pending"}` | `{"ok": true}` 200; 409 on unknown/expired/used |
| GET | `/v1/settings/ai` | — | `{"catalog", "defaults", "projects", "effective"}` |
| PUT | `/v1/settings/ai` | `{"scope": "global"\|"project", "project": NAME, "roles": {...}}` or a whole `{"defaults", "projects"}` | the updated view; 400 on an unknown provider/model/role/effort |

Shapes:

```
project      {name, repo, url|null, kind: "remote"|"local", ready: bool, conversations: int}
conversation {id, project, title, created, last_activity, message_count, pinned: bool,
              model, provider, ai: {provider, model, effort}}
             (``provider`` is the CLI that owns the session, ``ai`` the boss triple
              in force right now -- the live setting, or the fallback that answered)
message      {role: "user"|"assistant"|"system", text, ts, stopped: bool,
              usage: {input_tokens, output_tokens, total_tokens}|null}
turn         {thinking: true, step: int, started_at: float, updated: float,
              phase: "model"|"tool"} | null      (null = the conversation is idle)
usage        {total_tokens: int, session_tokens: int,
              context_tokens: int|null, context_window: int|null,
              provider: str, model: str,
              quotas: {agy: str|null, vibe: str|null, claude: str|null}}
task entry   {id, status}   (from GET /v1/conversations/{id}; "unknown" when the
                             queue cannot answer, skipped when it answers 404)
```

`usage` is what the TUI's `#chat-usage` strip paints, and every field is a real
figure or `null` -- never an estimate. `total_tokens` is the conversation's
spend across every session and provider (a rollover never resets it);
`session_tokens` is the session that is current now, and `context_tokens` /
`context_window` are the real numbers the context bar divides: the current
session's own context (the vibe session's `meta.json` on this host, else the
newest turn's `input_tokens`, else `session_tokens`) over the active model's
`context_window` from `fleet_ai_config.py`'s catalog (agy, vibe and claude).
A rolled-over session's spend is never used for the bar. `quotas` carries a
provider's exact remaining plan/quota only when a real source exposes one (an
injectable probe on the server); otherwise it is `null`, which the client
renders as `not available`. The object is resolved server-side, so a client
with no `$VIBE_HOME` of its own (a Mac, Termux) is exactly as accurate.

`created`, `last_activity`, `ts` are epoch seconds (UTC). Entries written by
older versions lack `pinned`/`tasks` and read as `false`/`[]`. Unknown body
keys are a 400 (equal-key-set check); a message text longer than 20000
characters is a 400.

## Task actions: the prepare/confirm handshake

The Mac's token is a **chat** token, and a chat token must be able to drive the
whole flow — but it must never be able to destroy anything with one request:
a submit-token holder cannot cancel, requeue or note a task with one request: the server only executes a confirm that matches a fresh prepare.
Every destructive action is therefore two requests, and the queue tokens
(`--queue-actions-token`, `--queue-submit-token`) exist only inside this
server — never in a request body, never in a header, never logged:

- `POST /v1/tasks/{id}/action` **prepares only**: it makes **zero** requests to
  the queue. Body `{"action": "cancel"|"requeue"|"note-requeue", "note":
  str|null}` — `note` is required for `note-requeue` (1..4000 characters,
  UTF-8 encodable) and must be absent or null for the other two. Reply 201
  `{"pending": "<64 hex>", "expires_in": <int seconds>, "summary": "<one plain
  line naming exactly what will happen>"}` (`summary` collapses the note's
  whitespace for display; the note itself is stored verbatim). 400 on an
  unknown action, a missing/oversized note, a note on the other actions,
  unknown keys or a bad task id; 401/403 like every route.
- `POST /v1/tasks/{id}/confirm` is the **only** request that executes. Body
  `{"pending": "<64 hex>"}`. Reply 200 `{"ok": true, "action": ...,
  "task_id": ..., "result": {...}}`. Any mismatch — missing, unknown,
  expired, already-used id, or a pending prepared for a different task — is
  409 `{"error": "unknown or expired pending action"}` with **no queue call**,
  and the body never echoes the id. A confirm that names a different task id
  does not consume the right pair's pending.
- `POST /v1/tasks/{id}/abort` drops a prepare without executing: body
  `{"pending"}`, reply 200 `{"ok": true}`; unknown/expired/used/mismatched
  ids are 409 with no queue call.
- `GET /v1/tasks/{id}/log` is read-only: the queue's
  `/v1/tasks/{id}/log` with the actions token (a queue without it falls back
  to `GET /v1/tasks/{id}` rendered as text), capped at 256 KB — reply 200
  `{"log": str, "truncated": bool}` (`truncated: true` when the cap cut it);
  404 `{"error": "unknown task"}`. The body is never written to the server
  log.

The pending store (`fleet_cockpit_pending.py`, stdlib only, one
`threading.Lock`, injectable clock for tests) holds at most one live pending
per `(kind, task_id, action)` — `kind` is `"task"` or `"machine"` — a new
prepare replaces the old one — and at most 64
live entries (the oldest is evicted), so a leaking client cannot grow it.
Each pending id is 32 random bytes from `secrets.token_hex(32)`, compared with
`hmac.compare_digest`, single use, and bound to `(kind, task_id, action, note)`: a
note cannot be swapped between prepare and confirm, and a pending prepared as
one kind can never be consumed as the other. TTL is `--pending-ttl`
seconds (default 120, must be positive); expiry is lazy (checked on use) plus
pruned on every prepare — no background thread, no timer, no sleep in a
request.

Execution on confirm, all through the server-held tokens:

- `cancel` → queue `POST /v1/tasks/{id}/cancel` with the actions token (a
  queue without the per-task route answers the typed `POST /v1/actions`).
- `requeue` → queue `POST /v1/tasks/{id}/requeue` with the actions token.
- `note-requeue` → the queue cannot carry feedback on a requeue, so the
  server derives a new task through the submit path: id `<id>-r<revisions+1>`,
  same project, same `paths`/`acceptance`/`base_sha`, brief = the old brief
  plus a `## Feedback` section holding the note verbatim — then cancels the
  old task, in that order. If either step fails the reply is 502
  `{"error": "queue action failed", "result": {...}}` and the `result` JSON
  records what did happen (a failing submit cancels nothing).
- Queue failures on cancel/requeue map to 502 with a generic error; an unknown
  task is 404.

The TUI drives this with two presses: `c` cancel, `r` requeue, `e` note +
requeue (a one-line note input; Enter prepares), `l` the full log in a
`LogScreen`. The first press shows one status line built from the server's
`summary` (`c again to cancel <id>  (Esc cancels)`); the second press of the
same key on the same task confirms. Any other key, a selection change, a
filter change or Esc aborts (best-effort `abort`, errors ignored), and a
pending action never survives 30 s of idle client-side either. Conversations
moved to `v` so `c` can mean cancel.

## Machine pause / resume: the same handshake

Machines (runners) are controlled with the exact step-2 mechanism — the same
`PendingStore`, the same TTL/single-use/binding rules, the same roles
(`{"chat", "actions"}` on every route) — reusing `fleet_cockpit_pending.py`
with `kind="machine"` and the runner name as the id: the pending id is bound
to `("machine", runner, action)`, so it can never be consumed by a task
confirm naming the same id (and vice versa). There is no second pending
mechanism.

- `POST /v1/machines/{runner}/action` **prepares only** and makes **zero**
  queue requests. Body `{"action": "pause"|"resume"}` (any other key set is a
  400, an unknown action is a 400, a malformed runner name is a 404). Reply
  201 `{"pending": "<64 hex>", "expires_in": <int>, "summary": "<one plain
  line>"}` — e.g. `pause vivobook (no new work; a running attempt finishes)`.
- `POST /v1/machines/{runner}/confirm` is the **only** request that
  executes. Body `{"pending"}`. Reply 200 `{"ok": true, "action": ...,
  "runner": ..., "paused": <bool>, "changed": <bool>}`. Any mismatch —
  missing, unknown, expired, used, or prepared for a different runner — is
  409 `{"error": "unknown or expired pending action"}` with no queue call
  and the id never echoed. Execution first reads the queue's
  `GET /v1/runners` (actions token): a runner the queue does not know is a
  **404 `{"error": "unknown machine"}` and never reaches the pause/resume
  call. Otherwise it runs the queue's typed `POST /v1/actions` with
  `{"action": "pause_runner"|"resume_runner", "runner": ...}` and the
  server-held actions token. `pause` on an already-paused machine and
  `resume` on an unpaused one are still 200 with `changed: false`
  (idempotent and honest: `paused` reports the resulting state).
- `POST /v1/machines/{runner}/abort` drops a prepare without executing:
  200 `{"ok": true}`, 409 on unknown/expired/used/mismatched ids.
- `GET /v1/machines` is read-only: the queue's `GET /v1/runners` with the
  actions token, mapped to `{"machines": [{"runner", "arch", "online",
  "paused", "roles", "health", "provider"}]}` (`provider` is the runner's
  first provider, `null` when it has none). 502 when the queue is not
  configured or unreachable.

The TUI drives this with two presses on the selected machine box: `P` pauses,
`U` resumes — first press shows the server's `summary` in the status line,
second press confirms, Esc/selection change/any other key aborts. A paused
machine's box shows the state word in its title (`vivobook paused`).

## Tasks on the conversation that created them

A conversation records the ids of the tasks created from it in
`conversations.json` under `tasks` (a list, newest last, deduplicated, capped
at 100; the same atomic write as every index change; old entries without the
key read as `[]`). When a session submits a task through `fleet-submit`
(below), the turn that ran the session drains its submit-spool lines and
records each returned id on that conversation. `GET /v1/conversations/{id}`
then returns `tasks` as `[{"id", "status"}]` — newest last, at most 5 — with
each id resolved through the queue's `GET /v1/tasks/{id}` (actions token);
a task id the queue answers 404 for is **skipped**, and a queue that cannot
answer keeps the id with status `"unknown"`, so a stale id never breaks the
screen. The TUI chat screen renders one `tasks: <id> <state word>, ...` line
from that list (fleet-status wording, not a new vocabulary).

### fleet-submit: agent-created tasks from a conversation

Inside the session's `VIBE_HOME` (`~/.vibe-cockpit`) the server installs one
guarded helper at startup — `<vibe-home>/bin/fleet-submit`, mode 0755 — and
puts `<vibe-home>/bin` on the `PATH` of every vibe turn. It is deployed by
`cockpit_server.py` itself (the script is embedded in it), so the file is
deploy-side state, not a repo file:

    fleet-submit --repo NAME --task-file - --paths P --acceptance C

It reads the task brief from `--task-file` (`-` is stdin), resolves `NAME`
against the cockpit's own `projects.json`, computes `base_sha` with
`git -C <repo> rev-parse HEAD`, and POSTs
`{"project", "base_sha", "task", "paths", "acceptance"}` (plus `commits_b64`
when the base is not on origin, see `docs/shared-queue.md`) to the queue's
`/v1/tasks` submit path with the **submit token the server already holds**
(the token file named by `$FLEET_QUEUE_SUBMIT_TOKEN_FILE`; the token itself
never enters the vibe environment, argv or a log). It prints **only the new
task id** on stdout. It refuses — stderr message, non-zero exit, no queue
call — a repo not in the cockpit's project list, any path outside the repo's
top level (absolute, `..`, or resolving through a symlink outside the repo),
and a task text over 8000 characters. On success it also appends
`{"session": $FLEET_COCKPIT_SESSION, "task_id": <id>}` to the submit spool
(`$FLEET_COCKPIT_SPOOL`) — under the exclusive `flock` on
`<spool>.lock`, the same lock the server's drain holds around its
read-drain-rewrite, so a line appended while a drain runs is never lost; the
lock file is a never-replaced sidecar because the drain swaps the spool's
inode with an atomic replace. The server drains the spool after the turn and
records the ids on the conversation. The queue url, token file, project list
and spool paths
reach the helper only through the turn environment
(`FLEET_QUEUE_URL`, `FLEET_QUEUE_SUBMIT_TOKEN_FILE`, `FLEET_COCKPIT_PROJECTS`,
`FLEET_COCKPIT_SPOOL`, `FLEET_COCKPIT_SESSION` — the session id is injected
per turn by the server's vibe wrapper). Nothing else is exposed: the session
prompt (the preamble of the first message) gains one paragraph — tasks are
created with `fleet-submit`, never with `git`, `fleet` or `curl`, and the id
it prints is the one to report.

## Swappable AI: which provider, model and effort each role runs on

Three roles do the work, and each resolves to one `(provider, model, effort)`
triple from `<home>/ai_settings.json` (0600, written atomically):

| role | what it does | starting default |
|---|---|---|
| `boss` | the chat in this cockpit | `antigravity` / `Gemini 4 Neon (High)` / `high` |
| `worker` | writes the code (the queue's worker adapter) | `vibe` / `deepseek-v4-1-flash-1017` / `high` |
| `critic` | reviews it (the queue's review adapter) | `claude` / `sonnet` / `medium` |

`defaults` holds one triple per role and `projects` an optional override per
project; a project override wins over the global one. Everything is validated
against the catalog on the way in, so an unknown provider, model, role or
effort is a 400 and nothing is written. A role's model must declare that role
in the catalog: `claude` models are critics only, so the worker can never be
pointed at one.

The catalog lives in `fleet_ai_config.py` (`DEFAULT_CATALOG`), one entry per
provider and one per model, and an optional `<home>/ai_catalog.json` merges
over it -- adding a provider or a model later is **one entry**, no code change
and nothing to touch in the TUI. An overlay is validated field by field and
merged onto the entry it extends before any default is filled in, so extending
a provider never costs it its `label`, its `context_window` or its
`supports_effort_flag`. Each model entry says its `context_window`, which
`roles` it may serve, the `efforts` it takes, and whether the CLI accepts an
effort flag at all (`supports_effort_flag`: the Gemini model names already
carry their effort, so `agy` is never handed `--effort` -- see
`workers/_agy_effort.sh`, which both agy adapters use).

A provider is named the way the runners advertise it (`config/workers.json`
calls Antigravity `antigravity`), and `agy` -- the CLI's own name -- is
accepted everywhere a provider is written: the catalog, `ai_settings.json`, a
project override and a submitted task's `ai` pins all canonicalize it to
`antigravity`, so a task pinned to `agy` reaches the machine that advertises
`antigravity` instead of falling back to Mistral.

`vibe` / `mistral-large-4-0` can serve every role and is the fallback: a chat
turn whose resolved provider is missing, signed out, out of quota (`429`,
`RESOURCE_EXHAUSTED`) or otherwise unavailable is answered by Mistral instead,
with one plain-words `system` row in the transcript saying so; a queued task
whose worker or critic provider is benched, out of quota or advertised by no
online runner runs on Mistral with a `fallback_note` on the attempt (see
`docs/queue.md`).

Nothing needs a restart: a change is read on the very next message or task.
The chat header of every conversation -- the pinned boss included -- follows
the live settings at once, and the next message starts a **fresh session with
the old conversation carried over as a summary** whenever any part of the
triple changed (another provider, another model of the same provider, or
another effort: a resumed session keeps the model it was created with). The
transcript notes that switch in one plain-words row. The one exception is a
session that really fell back: its header keeps showing the provider and model
that answered until a turn succeeds again on the resolved role.

In the TUI, `s` opens the settings screen: one scope at a time (`global
(default)` or a registered project), the three role rows, and provider, model
and effort cycled independently (up/down picks the row, left/right the value,
Tab the column, `enter` saves through `PUT /v1/settings/ai` off the UI thread,
`R` drops a project's overrides, Esc closes). The chat header shows the model
that is answering, so a fallback is visible there as well.

A whole-document save (`{"defaults", "projects"}`) and a scoped save both run
under one lock, so two settings saves at once never lose one another's roles.

`fleet-submit` reads the same live settings to pin each task's `worker` and
`critic`, and a fresh install has no `ai_settings.json` yet: the helper then
pins the shipped defaults, so the very first task already runs on the
configured roles instead of on whatever the queue happens to place it on.

Flags: `--ai-home` (default `--home`) is the directory holding
`ai_settings.json` and the optional `ai_catalog.json`, and `--agy-cmd` is the
Antigravity CLI prefix (default `agy`) the boss role uses when it runs on
`antigravity`.

## The pinned boss conversation

At most one conversation is `pinned: true` in `conversations.json`. On first
start (no `conversations.json` yet) the server creates it when no
conversation is pinned: title `boss`, project = the first project of
`projects.json` (the first sidebar project), session on the server default
model (pinned at its first turn). `GET /v1/conversations` returns the pinned
conversation **first**; with `?project=NAME` the list is that project's
conversations plus the pinned one, still first — so the boss shows at the
top of the list in every project view. `POST /v1/conversations` accepts an
optional `"pinned": true` (must be a boolean, else 400) and keeps at most one
pinned conversation: pinning a second one unpins the first. The TUI marks
the pinned row with a leading `*` and puts it before everything else. There
is no delete route; deletion is out of scope.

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

## The boss conversation's admin side

Only the **pinned** conversation has admin powers; every other conversation is
strictly coding-only. A coding-only turn gets no `fleet-admin` file in its own
helper directory, no `FLEET_ADMIN_*` variables, no `<vibe-home>/admin-bin` on
`PATH`, and a coding-only preamble (no admin instructions at all). Its
`POST /v1/conversations/{id}/confirm` is a `403`, and the admin routes answer
`401` without a valid per-conversation token (a chat token is a `403`).

The boss conversation's first message carries the admin preamble: normal coding
work still goes through `fleet-submit` and never needs a confirmation, and risky
admin work goes through `fleet-admin`. The server deploys that helper 0700 at
`<vibe-home>/admin-bin/fleet-admin` (its own directory, never next to
`fleet-submit`) and puts it on `PATH` **only** for the boss session, together
with `FLEET_ADMIN_URL` (this machine's loopback listener),
`FLEET_ADMIN_CONVERSATION` and a random `FLEET_ADMIN_TOKEN` minted per
conversation. The token is compared by digest, kept in memory only, and never
logged, echoed or written to a file.

Read-only verbs answer at once and never show a card: `status`, `runners`,
`machines`, `logs --task ID`. Risky verbs make a **plain-words** card and wait
for the human:

| verb | the card says |
|---|---|
| `apply --task ID` | "Apply the finished patch for `<id>` to agent-orchestrator (local commit as blackdragoon26, signed off)" |
| `push` | "Push agent-orchestrator commits to main via worker-1 after the privacy scan" |
| `restart --service fleet-cockpit` | "Restart fleet-cockpit on vivobook" |
| `activate --sha SHA` | "Activate `<sha7>` across vivobook, worker1, oracle-main (pause, backups, queue first, runners, cockpit, resume)" |
| `remote --host H --command C` | "Run a command on H as fleet: C" |

`POST /v1/admin/run {"action", "detail"}` (role `admin`) answers `200` with the
output for a read-only verb, and `202 {"confirm": {...}}` for a risky one. The
helper then polls `GET /v1/admin/pending/{confirm_id}` (role `admin`): `pending`
until the human answers, then `done` with the real output (the first poll after
an approval executes it, exactly once), `cancelled`, `expired` or `failed`. A
`cancel`, an expiry (`--confirm-ttl`, 600 s) or the helper's own 600 s wait runs
nothing and prints `Cancelled by user`.

The TUI answers with `POST /v1/conversations/{id}/confirm
{"confirm_id", "decision": "approve"|"cancel"}` (chat token): `200` once,
`409` on any second answer, `403` for a non-pinned conversation. `GET
/v1/conversations/{id}` carries the pending card as `"confirm"` (or `null`), so
leaving the chat screen and coming back shows the same card. In the chat view a
bare `y`/`n` answers it while the input is empty (so typing "yes, but move it"
still types), and the card's `[y] Go ahead` / `[n] Cancel` buttons do the same
with a click.

The hard rules are Python, not prompt text, and are checked **before** any card
is prepared -- a confirmed request that trips one is still refused: never
Myprod; never push `bpfilter`, `hami` or anything but `agent-orchestrator`;
never `--force`, `--force-with-lease`, `reset --hard` or `filter-branch`; never
push without a clean `privacy_scan.sh`; every commit `blackdragoon26
<sankalp.jha9643@gmail.com>` with `-s` and no AI attribution; `oracle-main` only
ever as user `fleet`; never `sudo`, never destructive recursive deletes outside
temp/worktree cleanup, never `~/.ssh`, `~/.config` (except the fleet tool's own
folder), `/etc`, `/boot`, `/mnt/backup`.

`--privacy-scan PATH` is what the push action runs (`privacy_scan.sh <repo>
<base>`); unset means every push is refused. `--admin-repo-root` is the local
agent-orchestrator checkout, `--admin-base-sha` the base the scan and the author
checks compare against, `--admin-timeout` the per-command limit and
`--admin-dry-run` reports what would run without running anything (diagnostics
and the offline tests).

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
  --max-turns 8 --max-tokens 90000 --time-limit 240 --turn-timeout 300
```

`--max-turns`, `--max-tokens` and `--time-limit` are **accepted and
superseded**: a user message no longer has per-message limits, so the values
are ignored (the service unit does not have to be edited) and vibe is given
the guard numbers as its chunk limits instead. `--runaway-tokens` (default
2000000) and `--runaway-seconds` (default 1800) are the one hidden guard per
message; `--rollover-tokens` (default 70% of the model's context window, never below
140000) is when the session is replaced transparently. `--turn-timeout` is still the hard per-subprocess kill.

`--host` refuses wildcard/unresolvable addresses. `--tokens` must be 0600-ish
with `[0-9a-f]{64}` digests. `--queue-submit-token` / `--queue-actions-token`
may be unset or nonexistent (registration is then skipped with a warning; task
actions and the log then answer 502, and the tokens are never logged).
`--pending-ttl` (default 120 s, must be positive) sets how long a prepared
pending action stays confirmable. If `--vibe-home` is missing the server logs
one line and still serves; the first turn then fails loudly.
`python3 cockpit_server.py --help` documents every flag.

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
  --max-turns 8 --max-tokens 90000 --time-limit 240 --turn-timeout 300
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

`POST /v1/conversations` (with a message) or `POST .../messages` runs one user
message under a per-conversation lock (a second concurrent POST for the same id
gets 409 `busy` immediately, naming the live `turn`; different conversations
run in parallel). One message is **not** one subprocess: `fleet_cockpit_chat`
runs it over as many vibe runs as it needs.

Each run is:

- create: `vibe -p <prompt> --session-id <uuid> --workdir <repo> --model <alias>
  --output streaming --output-dir <home>/turns/<conv>/<n> --max-turns 100
  --max-tokens <runaway-tokens> --time-limit <runaway-seconds> --auto-approve`
- resume: `vibe -p <prompt> --resume <uuid> --output streaming --output-dir
  <dir> --max-turns 100 --max-tokens <runaway-tokens> --time-limit
  <runaway-seconds>` (no `--workdir`/`--model` again)

with `VIBE_HOME=<--vibe-home>`, cwd = the project repo, stdin `/dev/null`,
`start_new_session=True`. The first message of a conversation is sent as
`<preamble>\n\n<user text>` — the preamble (at most ~15 lines: project name,
absolute repo path, branch, sorted top-level entry names capped at 40, one line
about the fleet queue plus the instruction to queue the work straight away with
`fleet-submit` and read repository files only when the brief cannot be written
without them; never file contents) is built by `cockpit_server` and is never
shown back: the stored user message is exactly what the caller sent.

stdout is read as it arrives: Vibe 3.2.3 `--output streaming` prints **one JSON
entry per line** (`/usr/bin/vibe --output streaming` on a one-line prompt emits,
in order, a `message` entry with `role: "user"`, a `reasoning` entry, then a
`message` entry with `role: "assistant"`; a tool call adds an `effect` entry
carrying `detail.toolName`/`state.output`; `callback` exists for callbacks).
Each new entry id of type `reasoning`/`effect`/`callback`/assistant `message` is
one **step**, counted live and mirrored to `active_turns.json`; a repeated id
updates its entry in place. The reply is the joined text of the last
`role: "assistant"` message entry, and usage comes from
`<output-dir>/export.json` (`usage`, `outcome`, `error.code`, `steps`).

Auto-continue: when a run stops on a chunk limit (`turn_limit`, `token_limit`,
`price_limit`, `deadline`, `length`, or a bare exit 3) while the message is
inside the guard, the engine resumes the same session with `continue` and
appends the text. No synthetic user row is stored and no limit wording ever
reaches the transcript. Two consecutive continues that produce nothing end the
message instead — a broken subprocess cannot loop forever.

The single hidden guard: 2 000 000 tokens or 1800 s of wall clock per message
(`--runaway-tokens`/`--runaway-seconds`). On a trip the engine answers with a
plain-English note ("I stopped this message at the safety guard … say
"continue" and I will pick the work back up") and `stopped: true`; raw
`turn_limit`/`token_limit` strings are never exposed. Our own `--turn-timeout`
kill is continued only when that run had produced steps, otherwise it stores
the per-step time-limit note.

Session rollover: when the current session has spent `--rollover-tokens`, or
vibe answers a `context_too_long` error, the engine writes a bounded summary of
the conversation, the user's own last five messages in full and the path of the
whole transcript into a **new** session (fresh uuid, `session_generation` +1,
`session_tokens` reset, `total_tokens` kept), records a `role="system"` marker
("started a fresh session - the earlier conversation was summarized and carried
over") and answers the pending message seamlessly.

Failure handling: exit 1/2 with empty stdout answers 500 with the stderr tail
and stores nothing (a first message that fails leaves no conversation behind);
a `Tool call denied:` stderr line is not an error; stdout with no parseable
entry answers 500 `{"error": "vibe output unreadable"}` with the raw tail kept
in the server log only. A provider that cannot serve the turn at all -- signed
out, out of quota, CLI missing -- is answered by the fallback provider instead;
when even that is gone the reply is 503 `{"error", "provider"}`, which says the
provider is down, not that the server broke. An asynchronous turn that fails
stores a plain-English assistant message instead of raising into the request
thread.

Live state: `GET /v1/conversations/{id}` returns `turn` (or null), so a TUI can
attach to a turn it did not start, and keep painting `thinking... (step N)`
after leaving and re-entering the conversation. After the turn, the
submit-spool lines of every session it used are drained and recorded on the
conversation (`tasks`).

## Tests

```sh
python3 -m unittest test_ai_config test_cockpit_agy test_cockpit_store test_cockpit_vibe test_cockpit_chat test_cockpit_server test_cockpit_client test_cockpit_pending test_cockpit_admin -v
python3 -m unittest discover -q
```

plus the TUI half: `test_fleet_tui` (machine `P`/`U` two-press, Esc/selection
aborts, the paused box word, the chat `tasks:` line, the pinned row first with
`*`, the multi-line `#chat-input`/`#newconv-input` — every pasted line kept,
`Enter` sends, `Ctrl+J` newlines — the live `thinking... (step N)` line
surviving leaving and re-entering, and the boss's plain-words confirm card with
its `y`/`n` keys and its `[y] Go ahead`/`[n] Cancel` buttons at 80x24, 100x30
and 140x44), `test_fleet_tui_model`, `test_fleet_tui_cache`, `test_fleet_tui_cli`.

The suites need no network and no textual: the queue is a fake HTTP server
in-process (or an injected fake), `--vibe-cmd` points at a stub script the
tests write into a `tempfile.mkdtemp()`, git "clones" of the allowed prefixes
stay on disk via a `url.<dir>.insteadOf` rule in the server's HOME, and only
temp dirs are read or written — never the real `~/.fleet-cockpit`, `~/.vibe*`
or `~/.fleet-client`. Runtime is a few seconds with no sleeps longer than
0.2 s.
