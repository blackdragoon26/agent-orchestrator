# GPU machines

A GPU machine is a normal pull runner that comes and goes. It only takes tasks
that ask for a GPU. With no GPU online those tasks wait in the queue.

| | your own NVIDIA machine | a rented AMD machine |
|---|---|---|
| plug in with | `--token-file` | `--rented` |
| takes tasks tagged | `gpu` | `gpu` and `rented` |
| also has the tag | `nvidia` | `amd` |
| after unplugging | keeps its clone in `~/.fleet-gpu` | deletes its clone and logs |

Needed on the machine: Linux, Python 3.10+, git, this repo, and a working
`nvidia-smi` or `amd-smi`. No AI login and no GitHub login.

## Once per machine: give it a token

On any trusted machine, make a token and its digest:

    python3 -c 'import hashlib, secrets; t = secrets.token_urlsafe(32); print(t); print(hashlib.sha256(t.encode()).hexdigest())'

On the queue machine, add the digest to `tokens.json` with a policy, then restart
the queue server (it reads the file at start):

    "runners": {"gpu-own": "<digest>", "gpu-rented": "<digest>"},
    "runner_policy": {
      "gpu-own":    {"opt_in_tags": ["gpu"], "roles": ["work"]},
      "gpu-rented": {"opt_in_tags": ["gpu", "rented"], "roles": ["work"]}
    }

The policy makes the queue itself enforce the limits. Use a new token for every
rental and remove its line afterwards.

## Plug in your own machine

Use a separate user account on it, so tasks cannot read your files. Save the token
in a file with mode 0600, then:

    bin/fleet gpu plug --queue <queue-url> --project <name> --repo https://<host>/<owner>/<repo> \
        --token-file ~/.fleet-gpu.token

It checks the card, prints its name and memory, clones the repo and joins. It
stays in the foreground. To leave, press Ctrl-C or run `bin/fleet gpu unplug` in
another terminal. `bin/fleet gpu check` only shows the card.

## Use a Windows laptop, with an icon

The laptop needs its NVIDIA driver, Python, and OpenSSH Server with your key. No
WSL, no Tailscale app, no fleet software and no token. The runner stays on an always-on Linux
machine that can reach the laptop with `ssh`.

Build the small program that connects the laptop to your tailnet (it uses
Tailscale's `tsnet` library), on any machine with Go:

    cd deploy/windows-gpu/tailnet
    GOOS=windows GOARCH=amd64 CGO_ENABLED=0 go build -trimpath -ldflags "-s -w" -o ../gpu-share.exe .

Copy `gpu-share.exe` and `install.ps1` into one folder on the laptop. There, once,
as administrator:

    powershell -ExecutionPolicy Bypass -File install.ps1 -Name "<you>"

This puts an icon on the desktop. The first time, its window shows a login link:
open it and approve the machine `gpu-laptop` (`-Machine` picks another name). Turn
off key expiry for it in the Tailscale admin page, or it asks again after some
months.

While the window is open, you can `ssh <user>@gpu-laptop`, the fleet can use the
card, and the laptop stays awake. Closing it ends every ssh session and takes the
laptop off the tailnet. It also starts off after a restart. ssh listens on the
laptop itself only, so this window is the only way in.

On the always-on machine:

    bin/fleet gpu plug --ssh <user>@<laptop> --queue <queue-url> --project <name> \
        --repo https://<host>/<owner>/<repo> --token-file ~/.fleet-gpu.token

To keep it running, use `deploy/gpu/fleet-gpu.service`. That machine needs its own
ssh key on the laptop, without a passphrase; test it with `ssh <user>@<laptop>`.

It waits while the laptop is off. For each task it copies the commit's files over
and runs the command with `cmd.exe`, so a `gpu-run:` line must be a Windows
command. Tasks run as the laptop's user and can read that user's files. If the
laptop goes away mid task, the task goes back in the queue.

For PyTorch, install a CUDA build. A plain `pip install torch` gives Windows the
CPU-only one:

    python -m pip install torch --index-url https://download.pytorch.org/whl/<cuda-version>

Games and other apps share the card's memory and speed, so close them for big jobs.

## Plug in a rented machine

The machine never joins your network. From a trusted machine that reaches the
queue, open one ssh session that carries only the queue port, with no agent
forwarding:

    ssh -a -t -o ExitOnForwardFailure=yes -R 127.0.0.1:8787:<queue-host>:8787 <user>@<rented>

Inside that session, in a clone of this repo:

    bin/fleet gpu plug --rented --queue http://127.0.0.1:8787 --project <name> \
        --repo https://<host>/<owner>/<repo>

It asks for the token and never saves it. It refuses to start when it finds a
GitHub or AI login. The repo must be readable without a login.

**Cut its access:** close that ssh session. The queue is out of reach at once and
the running task goes back to the queue when its lease runs out.

## Send it a task

Push the commit first. The command goes on a `gpu-run:` line in the task text:

    fleet submit --repo . --require-tag gpu --require-tag nvidia --paths gpu-result.txt \
        --work-limit 1800 --task 'gpu-run: python3 -m pytest -q tests/gpu
    Record this run in gpu-result.txt. A failing run is still a valid record.'

For the rented machine use `--require-tag gpu --require-tag rented`. Leave
`--acceptance` out: it would run on the reviewing machine, which has no GPU.
Submit with `fleet submit`, without `--writer`.

The result is `gpu-result.txt`: the command, the card, the exit code and the last
20 kB of output. It is reviewed like any patch; read it with `fleet export`.
A command that runs past `--work-limit` is stopped and leaves no result.

## When the machine goes away

- Unplugged: the running task is back in the queue at once.
- Power or network lost: the task is back in the queue when its lease runs out
  (two minutes by default).
- Lost twice in the same task: it is `escalated`, so a person decides.
  `fleet requeue --id <task>` sends it again.
