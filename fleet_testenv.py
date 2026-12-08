"""Test support: an environment in which fleet.py can never reach a real model CLI.

guard() points FLEET_CONFIG at a fake workers.json whose workers are the stub
adapters in workers/, points FLEET_MEMORY_DIR at a temp folder unless the test
set one, and puts shims for every model CLI first on PATH. A shim
records the call in <tmp>/REAL_CLI_CALLED and fails, so a test that slips past
FLEET_CONFIG still cannot spend quota; real_cli_called() lets the test fail on it.
"""
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CLIS = ("codex", "vibe", "agy", "gemini", "claude")


def fake_worker(name="fake", **flags):
    entry = {"name": name, "enabled": True, "drain": True,
             "worker": str(ROOT / "workers" / "stub_worker.sh"),
             "review": str(ROOT / "workers" / "stub_review.sh"),
             "reset": {"type": "credits"}}
    entry.update(flags)
    return entry


def guard(tmp, env=None, workers=None):
    """Return a copy of env (default os.environ) with FLEET_CONFIG and the PATH shims set."""
    tmp = Path(tmp)
    env = dict(os.environ if env is None else env)
    shims = tmp / "cli-shims"
    shims.mkdir(parents=True, exist_ok=True)
    for cli in CLIS:
        shim = shims / cli
        shim.write_text(f'#!/bin/sh\ntouch "{tmp / "REAL_CLI_CALLED"}"\nexit 1\n')
        shim.chmod(0o755)
    cfg = tmp / "fake-workers.json"
    cfg.write_text(json.dumps({"workers": workers if workers is not None else [fake_worker()]}))
    env["FLEET_CONFIG"] = str(cfg)
    env.setdefault("FLEET_MEMORY_DIR", str(tmp / "memory"))  # never the repo's own memory/
    env["PATH"] = f"{shims}{os.pathsep}{env.get('PATH', '')}"
    return env


def real_cli_called(tmp):
    return (Path(tmp) / "REAL_CLI_CALLED").exists()
