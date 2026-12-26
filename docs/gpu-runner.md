# GPU machines

A GPU machine is a normal pull runner that comes and goes. It only takes tasks
that ask for a GPU. With no GPU online those tasks wait in the queue.

| | your own NVIDIA machine | a rented AMD machine |
|---|---|---|
| plug in with | `--token-file` | `--rented` |
| takes tasks tagged | `gpu` | `gpu` and `rented` |
| also has the tag | `nvidia` | `amd` |
| system tag | `linux`, or `windows` with `--ssh` | `linux` |
| container jobs | `linux-container`, with `--ssh` and WSL | no |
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

The laptop needs its NVIDIA driver and Windows' OpenSSH Server. No Tailscale app, no
fleet software and no token. WSL is only for container jobs (below). The runner stays on an always-on
Linux machine that can reach the laptop with `ssh`.

Build the small program that connects the laptop to your tailnet (it uses
Tailscale's `tsnet` library), on any machine with Go:

    cd deploy/windows-gpu/tailnet
    GOOS=windows GOARCH=amd64 CGO_ENABLED=0 go build -trimpath -ldflags "-s -w" -o ../gpu-share.exe .

Make a file `keys.pub` with the public ssh keys that may use the laptop, one per
line: the always-on machine's key (without a passphrase) and your own. Copy it,
`gpu-share.exe` and `install.ps1` into one folder on the laptop. There, once, as
administrator:

    powershell -ExecutionPolicy Bypass -File install.ps1 -Name "<you>"

It creates the standard Windows user `fleet-gpu` for the tasks. ssh lets in only
that user and only with one of those keys, never with a password and never as the
laptop's owner. The user is not an administrator, is not on the sign-in screen, and
is disabled while the window is closed. It cannot open the other users' home
folders, but like every Windows user it can read most folders made directly in
`C:\`, and change them, so keep private files out of those. Delete the folder you ran
this from: the script keeps a safe copy in `C:\Program Files\gpu-share`. To change the keys, run
`install.ps1` again (it keeps the name). The ssh settings from before are kept in
`C:\ProgramData\ssh\sshd_config.before-gpu-share`.

This also puts an icon on the desktop. The first time, its window shows a login link:
open it and approve the machine `gpu-laptop` (`-Machine` picks another name). Turn
off key expiry for it in the Tailscale admin page, or it asks again after some
months.

While the window is open, you can `ssh fleet-gpu@gpu-laptop`, the fleet can use the
card, and the laptop stays awake. Closing it ends every ssh session and takes the
laptop off the tailnet. Signing out does the same. It also starts off after a restart. ssh listens on the
laptop itself only, so this window is the only way in.

On the always-on machine:

    bin/fleet gpu plug --ssh fleet-gpu@gpu-laptop --queue <queue-url> --all-projects \
        --allowed-remotes <file> --token-file ~/.fleet-gpu.token

`--all-projects` serves every project registered on the queue. A new one is cloned within
a minute and a deleted one removed, also while the laptop is off. The file is the one that
`runner.py --allowed-remotes` uses. For a project that is not registered add `--project`
and `--repo`, or give only those two to serve just that one.

Connect once by hand first with `ssh fleet-gpu@gpu-laptop`, to accept its host key.
To keep the runner going, use `deploy/gpu/fleet-gpu.service`.

While it cannot use the card it says why (off, wrong key, unknown host key, no
`nvidia-smi`, broken driver) and tries again. For each task it copies the commit's
files over and runs the command as `fleet-gpu` with `cmd.exe`, so a `gpu-run:` line
must be a Windows command: also give the task `--require-tag windows` if you have
Linux GPU machines too. It means what it means at a normal prompt: `%VAR%` is
replaced, and an unknown `%NAME%` stays as it is. If the laptop goes away mid task,
the task goes back in the queue. While it is off, tasks wait. Give them
`--require-machine <runner name>`, so the queue shows what they wait for.

**Python for that user.** A Python installed "just for me" by the laptop's owner is
not visible to `fleet-gpu`. Install it for all users, as administrator, then close
and open the icon's window:

    winget install --id Python.Python.3.13 --exact --scope machine

Packages go into `fleet-gpu`'s own folder and need no administrator. For PyTorch,
take a CUDA build, because a plain `pip install torch` gives Windows the CPU-only one:

    ssh fleet-gpu@gpu-laptop "python -m pip install --user torch --index-url https://download.pytorch.org/whl/<cuda-version>"

A symbolic link in the repo arrives as a small text file with the link's target, as git
does it on Windows. Container jobs get real links.

Games and other apps share the card's memory and speed, so close them for big jobs.

## Container jobs on that laptop

A job in a Linux container with the NVIDIA card. It names a repo and commit, an image
or a Dockerfile, a command, and the files it wants back. Add Linux once, as
administrator, with the icon's window closed:

    powershell -ExecutionPolicy Bypass -File "C:\Program Files\gpu-share\install.ps1" -Linux

This installs WSL and nothing else: no Docker Desktop, no tray icon, no start menu
entry, nothing that starts with Windows. It needs virtualization turned on in the
BIOS, and it stops if somebody on the laptop uses WSL already. The first job then sets
up a small Linux with Docker (about 1 GB, kept in `fleet-gpu`'s own folder). The runner
offers `linux-container` from the next time the window is opened.

**What happens to a job.** It gets a fresh copy of that small Linux, runs there in a
container, and then the whole copy is deleted, with its images, build cache and data.
Only the result, the log and the wanted files come back. The copy can grow to 100 GB,
so the laptop needs 110 GB free. Closing the window stops the job and WSL as well.

**What a job can reach.** The container is unprivileged. Linux has no access to the
Windows drives, not even as root, and cannot start Windows programs. A job does reach
the internet and the network the laptop is in, like the Windows tasks do.

**Where the code comes from.** The task's own commit is sent to the laptop over ssh, so it
does not have to be pushed anywhere or be public. Only that commit goes, without its
history. Everything else is downloaded without a login and must be public: a repo named
with `gpu-repo:`, submodules, and images.

As a task, tagged `linux-container`:

    fleet submit --repo . --require-tag gpu --require-tag linux-container \
        --paths "gpu-result.txt gpu-files" --work-limit 3600 --task \
    'gpu-dockerfile: docker/Dockerfile
    gpu-files: out/report.json, out/plots
    gpu-run: python3 bench.py --out out
    Record this run in gpu-result.txt and gpu-files. A failing run is still a valid record.'

| line | |
|---|---|
| `gpu-image:` or `gpu-dockerfile:` | one of them; the Dockerfile is a path in the repo |
| `gpu-repo:`, `gpu-commit:` | only for another, public repo: its https URL and all 40 characters |
| `gpu-run:` | runs with `sh -c`, so the image needs a shell |
| `gpu-files:` | files or folders to bring back, up to 4 MB in all |
| `gpu-mode:` | `all-in` (default) or `lowkey` |
| `gpu-privileged:` | `yes` asks for a privileged container, see below |

`gpu-result.txt` ends with the last 20 kB of the output, `gpu-files/log.txt` has all of it
(up to 1 MB). The wanted files are next to it. If the job brings its own `log.txt`, the
output is in `gpu-files/fleet-log.txt`.

The repo is in `/work`, where the command starts. `/scratch` is an empty folder for
large data. Other file paths mean a place in the container.

Or without the queue, from any machine whose ssh key the laptop knows. Big files are
fine here, and `log.txt` holds the whole output:

    bin/fleet gpu job --ssh fleet-gpu@gpu-laptop --image <image> --run '<command>' \
        --repo <folder> --file out/report.json --out results/

`--repo` is a local repo, whose last commit is sent, or `--commit` names another one.
With an https URL the laptop downloads it, and `--commit` needs all 40 characters.

The laptop runs one job at a time. While one started by hand runs, the queue waits.

**All in or lowkey.** All in gives Linux every processor and three quarters of the
memory. Lowkey gives a quarter of both. Nothing limits the card itself: it is shared
with whatever else runs, and a job that needs more card memory than is free fails.
On a laptop with little memory an all-in job next to a game can make Windows enlarge
its page file until the next restart.

**Privileged containers** are for jobs that need them, such as a small Kubernetes. They
are off, and a person starts each one:

1. The job asks with `gpu-privileged: yes` or `--privileged`. It does not run. Its result is
   one command with a code in it.
2. The person pastes that command in a terminal on their own machine. It shows the job,
   asks, and runs it once.
3. The same job is sent again and now gets the log, the files and the exit code of that
   run. They also lie in `~/.fleet-gpu-asked/<code>` on the machine that asked, as
   `log.txt`, `files/` and `exit-code`, until then or for a week.

In a task, say that the first result is only a request, or the reviewer takes it for a
failed run:

    A privileged job is started by a person, never by the fleet. Until a person has done
    that, the GPU runner does not run it: it records exit code 1 and the "fleet gpu allow"
    command for that person. That record is then the expected result of this task.

Send the second task with exactly the same `gpu-...:` lines and commit. Any change to the job needs a new yes. For tasks, tell the runner what the person pastes:

    bin/fleet gpu plug ... --allow-with \
        '<checkout>/bin/fleet gpu allow --ssh fleet-gpu@gpu-laptop --from <ssh name of the always-on machine>'

Without that, tasks get no privileged containers. The person's machine needs an ssh key for
both machines. This guards against mistakes, not against a hostile user of the always-on
machine, whose key opens the laptop as `fleet-gpu`. A privileged job is root in its own
Linux, but still without the Windows drives. It finds the driver's files in `/gpu-driver`.

**Take it away again**, as administrator with the window closed:

    powershell -ExecutionPolicy Bypass -File "C:\Program Files\gpu-share\install.ps1" -Remove Linux
    powershell -ExecutionPolicy Bypass -File "C:\Program Files\gpu-share\install.ps1" -Remove All

The first removes WSL and everything of the container jobs. The Windows feature
`VirtualMachinePlatform`, which it needs, stays on: other programs may use it. The second also removes the
icon, the user `fleet-gpu` with its files, and the ssh settings. Windows' OpenSSH Server
stays installed but off. Delete the machine in the Tailscale admin page yourself.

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

The commit need not be pushed ([how](shared-queue.md#tasks-from-unpushed-commits)). The
command goes on a `gpu-run:` line in the task text:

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

- Unplugged: the command is stopped, then its task is back in the queue. If the
  laptop cannot be reached, the runner keeps the task until it can stop the command.
- Power or network lost: the task is back in the queue when its lease runs out
  (two minutes by default).
- Lost twice in the same task: it is `escalated`, so a person decides.
  `fleet requeue --id <task>` sends it again.
