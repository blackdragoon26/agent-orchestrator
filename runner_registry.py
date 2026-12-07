#!/usr/bin/env python3
"""Local runner registry stored in FLEET_HOME/runners.json."""

import fcntl
import json
import os
import tempfile
from pathlib import Path


def _registry_path():
    return Path(os.environ.get("FLEET_HOME", Path.home() / ".fleet")) / "runners.json"


def _read_registry(path):
    try:
        with path.open(encoding="utf-8") as registry:
            return json.load(registry)
    except FileNotFoundError:
        return []


def register(runner_dict):
    """Save or replace a runner by hostname.

    Supply hostname, arch, workers (a list of available CLI names), and
    last_preflight in the runner record.
    """
    hostname = runner_dict["hostname"]
    path = _registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    # Lock a separate file so writers still share a lock after replacement.
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        runners = _read_registry(path)
        for index, runner in enumerate(runners):
            if runner["hostname"] == hostname:
                runners[index] = runner_dict
                break
        else:
            runners.append(runner_dict)

        with tempfile.TemporaryDirectory(dir=path.parent) as temp_dir:
            pending = Path(temp_dir) / path.name
            with pending.open("w", encoding="utf-8") as registry:
                json.dump(runners, registry, indent=2, allow_nan=False)
                registry.write("\n")
            pending.replace(path)


def all_runners():
    """Return the registered runners, or an empty list before registration."""
    return _read_registry(_registry_path())


def capable_runners(worker_name):
    """Return runners that reported the named worker CLI as available."""
    return [runner for runner in all_runners() if worker_name in runner["workers"]]


if __name__ == "__main__":
    print(json.dumps(all_runners(), indent=2))
