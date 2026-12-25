<div align="center">

# Fleet

**A task queue for coding agents that run on several of your own machines.**

One agent writes the change, your check runs, a different model reviews it, and you get a patch.

[![License: Apache 2.0](https://img.shields.io/badge/license-Apache_2.0-blue)](LICENSE)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)
![Dependencies: none for the core](https://img.shields.io/badge/core_dependencies-none-brightgreen)

[Try it](#try-it) · [How it works](#how-it-works) · [Real setup](#real-setup) · [Docs](#docs)

<img src="docs/images/dashboard.svg" alt="The fleet tui dashboard: two machines, the agents on them, and the tasks they are writing and reviewing" width="900">

</div>

## Why

Coding agents are good at small, clear tasks, but someone has to hand out the work and check
the results. Fleet does that part:

- **Uses the machines you have.** Runners pull work over HTTP. If one dies, its task goes to
  another.
- **No agent marks its own homework.** By default a different model on a different machine
  reviews every patch.
- **You get the reviewed patch, exactly.** Every patch is tied to its digest and git tree id.
- **You stay in charge.** Nothing reaches your branch until it is applied, and the push is yours.

It is a personal tool that I use every day, not a product. Expect rough edges, and the names
of my own machines in some defaults.

## Try it

You need git, bash and Python 3.10 or newer. No accounts, no API keys:

```sh
git clone https://github.com/blackdragoon26/agent-orchestrator.git
cd agent-orchestrator
bash demo.sh
```

The demo runs the whole loop on one machine in a throwaway folder, with stand-in agents
instead of real models. It takes a few seconds and cleans up after itself.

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

1. **Submit.** A task has a repo, a base commit, the files it is about, a description and a
   command that checks the result.
2. **Work.** A runner takes the task, makes a throwaway git worktree at the base commit and
   starts a coding agent in it. The result is stored as a patch.
3. **Check and review.** Another runner rebuilds exactly that patch and runs the check. If it
   passes, a different model reads the change (unless you pin the same one).
4. **Redo or escalate.** A rejected patch goes back once with the feedback. After that the
   task is escalated: a person decides.
5. **Apply.** A passed task is `ready`. `fleet apply` verifies the patch, stages it in your
   checkout and runs your tests. You commit and push.

Day to day, it looks like this:

```sh
fleet submit --repo ~/code/web-api --id retry-on-timeout \
  --task 'Retry a request that timed out' --paths 'client.py' \
  --acceptance 'python3 -m unittest test_client'
fleet watch --id retry-on-timeout
fleet apply retry-on-timeout
```

## Real setup

You need at least two runners and two different agents, because neither a runner nor a model
reviews its own patch. The simplest setup is a writer signed in on one machine and a different
agent on the other.

| Agent | Boss chat | Writes | Reviews |
| --- | :---: | :---: | :---: |
| Vibe (Mistral) | yes | yes | yes |
| Antigravity (Gemini) | yes | yes | yes |
| Claude | yes | yes | yes |
| Codex | no | yes | yes |

1. **Start the queue** on a private network such as Tailscale. Only this machine has to accept
   connections for tasks.
2. **Start a runner** on each machine. [docs/shared-queue.md](docs/shared-queue.md) has the
   commands and the token file for both.
3. **Set up the `fleet` command** on your laptop, and `fleet tui` if you want the dashboard
   (it needs Textual). [USAGE.md](USAGE.md) covers both.

The boss chat can also deploy to your machines. That part uses ssh.

## Before you run it

> [!WARNING]
> The queue is for people and machines you trust. An acceptance command is a shell command,
> so whoever holds a submit token can run code on every runner.

- Agents run as the runner's user. `config/exclusions.json` blocks patches to paths you name,
  but it is not a sandbox. Use a separate user or machine.
- Workers are told not to commit or push. Only the boss chat has a push command, and it
  works for one repo only.

## Docs

| Read this | For |
| --- | --- |
| [USAGE.md](USAGE.md) | Daily commands, the dashboard and settings |
| [docs/shared-queue.md](docs/shared-queue.md) | Running the queue and runners, tokens, task states |
| [docs/queue.md](docs/queue.md) | The review rules in detail |
| [docs/cockpit.md](docs/cockpit.md) | Project chats, the boss chat and deploys |
| [docs/gpu-runner.md](docs/gpu-runner.md) | Machines with a GPU that come and go |

<details>
<summary>About the old local system</summary>

`fleet.py` is the first version, for one machine without a server. It still works, but new
things go into the queue. Its docs: [DESIGN.md](DESIGN.md), [SCHEMA.md](SCHEMA.md),
[docs/metrics.md](docs/metrics.md) and [docs/secrets-audit.md](docs/secrets-audit.md).

</details>

## What is where

| Part | What it does |
| --- | --- |
| `queue_server.py`, `queue_store.py` | The queue: tasks, leases, patches and reviews in SQLite |
| `runner.py` | Runs on each machine, takes work and reviews, starts the agents |
| `workers/` | One small shell adapter per agent CLI |
| `fleet_queue_cli.py`, `bin/fleet` | The `fleet` command: submit, status, watch, apply |
| `fleet_tui.py` | `fleet tui`, the terminal dashboard |
| `cockpit_server.py`, `fleet_cockpit_*.py` | A chat per project that can queue tasks, and a boss chat that can also deploy |
| `queue_notify.py`, `queue_backup.py` | Phone alerts over ntfy, and backups of the queue |
| `deploy/` | systemd units, and the installer for a Windows GPU laptop |

## Tests

```sh
python3 -m unittest test_queue_store     # one file
python3 -m unittest                      # everything, takes a while
```

Without Textual the dashboard tests are skipped. The full suite is made for Linux: on a Mac
some tests fail because `/proc` and GNU `timeout` are missing.

## License

[Apache-2.0](LICENSE)
