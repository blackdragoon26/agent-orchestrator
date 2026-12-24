# Fleet

A task queue for coding agents that run on several of your own machines. You describe a
change and how to check it. An agent on one machine writes it, the check runs, a different
model reviews it, and you get a patch. Nothing reaches your branch until it is applied.

It is a personal tool that I use every day, not a product. Expect rough edges, and the names
of my own machines in some defaults.

## How it works

```mermaid
graph LR
    you((you)) --- cli[fleet command]
    you --- tui[fleet tui]
    tui --- cockpit[cockpit: chats and the boss]
    cockpit --- queue[(queue)]
    cli --- queue
    queue --- a[runner on machine A]
    queue --- b[runner on machine B]
    a --- worker[worker: writes the patch]
    b --- check[acceptance check]
    check --- reviewer[reviewer: another model]
```

1. **Submit.** A task has a repo, a base commit, the files it is about, a description and an
   acceptance command.
2. **Work.** A runner leases the task, makes a throwaway git worktree at the base commit and
   starts a coding agent in it. The result is stored as a patch with its digest and tree id.
3. **Check and review.** Another runner rebuilds exactly that patch and runs the acceptance
   command. If it passes, a different model reads the change (unless you pin the same one).
4. **Redo or escalate.** A rejected patch goes back once with the feedback. After that the
   task is escalated: a person decides.
5. **Apply.** A passed task is `ready`. `fleet apply` verifies the patch, stages it in your
   checkout and runs your tests. You commit and push.

Runners pull work over HTTP, so for tasks only the machine with the queue has to accept
connections. Deploys from the boss chat use ssh. If a runner dies, its lease runs out and the
task goes to another one.

## Try it

You need git, bash and Python 3.10 or newer, nothing else. This runs the whole loop on one
machine in a throwaway folder, with stand-in agents instead of real models:

```sh
bash demo.sh
```

For real use you need at least two runners and two different agents, because neither a runner
nor a model reviews its own patch. The agent CLIs are Vibe (Mistral), Antigravity (Gemini),
Codex, and Claude, which only reviews. The simplest setup: a writer signed in on one machine,
a different agent on the other. Put the queue server on a private network such as Tailscale.
[docs/shared-queue.md](docs/shared-queue.md) has the commands and the token file.

The dashboard, `fleet tui`, also needs Textual. [USAGE.md](USAGE.md) shows how to install it.

## The parts

| Part | What it does |
| --- | --- |
| `queue_server.py`, `queue_store.py` | The queue: tasks, leases, patches and reviews in SQLite |
| `runner.py` | Runs on each machine, leases work and reviews, starts the agents |
| `workers/` | One small shell adapter per agent CLI |
| `fleet_queue_cli.py` | The `fleet` command: submit, status, watch, apply |
| `fleet_tui.py` | `fleet tui`, the terminal dashboard |
| `cockpit_server.py` | A chat per project that can queue tasks, and a boss chat that can also deploy |
| `queue_notify.py`, `queue_backup.py` | Phone alerts over ntfy, and backups of the queue |

`fleet.py` is the first version, for one machine without a server. It still works, but new
things go into the queue.

More: [queue and reviews](docs/shared-queue.md), [chats and deploys](docs/cockpit.md),
[machines with a GPU that come and go](docs/gpu-runner.md), [daily commands](USAGE.md).

## Before you run it

- The queue is for people and machines you trust. An acceptance command is a shell command,
  so whoever holds a submit token can run code on every runner.
- Agents run as the runner's user. `config/exclusions.json` blocks patches to paths you name,
  but it is not a sandbox. Use a separate user or machine.
- Workers are told not to commit or push. Only the boss chat has a push command, and it
  works for one repo only.

## Tests

```sh
python3 -m unittest test_queue_store     # one file
python3 -m unittest                      # everything, takes a while
```

Without Textual the dashboard tests are skipped. The full suite is made for Linux: on a Mac
some tests fail because `/proc` and GNU `timeout` are missing.

## License

[Apache-2.0](LICENSE)
