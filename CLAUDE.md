# Fleet

A task queue for coding agents on several machines. Start with
`docs/shared-queue.md` (queue and reviews) and `docs/cockpit.md` (chats, boss, deploys).

- `queue_server.py` and `queue_store.py` hold the tasks. `runner.py` runs on each machine, leases work and reviews, and calls the adapters in `workers/`.
- `cockpit_server.py` and the `fleet_cockpit_*.py` files run the project chats and the boss. `fleet_tui.py` is the screen.
- `fleet_queue_cli.py` is the `fleet` command (`bin/fleet`).
- `fleet.py` is the old local system. It stays for now, but nothing new goes into it.
- Python 3.10 standard library only. Just the TUI needs more (Textual), from its own venv.
- Tests are plain unittest: `python3 -m unittest test_queue_store`. For the TUI tests use `~/.local/share/fleet-tui-venv/bin/python`.
- Every fix comes with a test that fails without it. Report the real last line of the test output, failures too.
- This repo is public: no addresses, host details, tokens or chat text in code, tests or docs.
- Agents never push, merge or deploy unless the owner asked for that exact step.
