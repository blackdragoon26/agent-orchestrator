"""Draw dashboard.svg, the picture in the README, from made-up machines and tasks.

Run from the repo root:
~/.local/share/fleet-tui-venv/bin/python docs/images/make_dashboard.py
"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
NOW = 1_800_000_000.0


def attempt(kind, runner, provider, start, end=None, verdict=None):
    return {"id": "%s_%012x" % (kind, int(start) * 48271), "kind": kind, "runner": runner,
            "provider": provider, "status": "done" if end is not None else "launching",
            "started": NOW - start, "ended": None if end is None else NOW - end,
            "verdict": verdict and {"verdict": verdict, "reason": "checked"}}


def task(name, project, status, text, paths, acceptance, *attempts):
    return {"id": name, "project": project, "status": status, "task": text, "paths": paths,
            "acceptance": acceptance, "revisions": 0, "last_feedback": "",
            "attempts": list(attempts)}


TASKS = [
    task("retry-on-timeout", "web-api", "running", "Retry a request that timed out",
         "client.py", "python3 -m unittest test_client",
         attempt("worker", "server", "vibe", 95)),
    task("csv-export", "web-api", "reviewing", "Add a CSV export", "export.py",
         "python3 -m unittest test_export",
         attempt("worker", "server", "vibe", 420, 190),
         attempt("review", "laptop", "antigravity", 60)),
    task("fix-dark-mode", "website", "running", "Fix the dark mode colours", "styles",
         "npm test", attempt("worker", "laptop", "antigravity", 210)),
    task("update-install-docs", "website", "queued", "Update the install page", "docs",
         "npm test"),
]


def runner(name, arch, providers, live, load, cpus, free, total):
    return {"runner": name, "arch": arch, "online": True, "paused": False,
            "providers": providers, "roles": ["work", "review"], "health": {"ok": True},
            "active_attempts": [
                {"attempt_id": a["id"], "task_id": t["id"], "kind": a["kind"],
                 "provider": a["provider"], "started": a["started"]}
                for t in live for a in t["attempts"]
                if a["runner"] == name and a["ended"] is None],
            "projects": {"web-api": ["work", "review"], "website": ["work", "review"]},
            "load1": load, "cpu_count": cpus, "mem_available_mb": free, "mem_total_mb": total}


class Client:
    def status(self):
        return TASKS

    def list_runners(self):
        return [runner("laptop", "arm64", ["antigravity", "claude"], TASKS, 3.2, 8, 9000, 16384),
                runner("server", "amd64", ["vibe", "codex"], TASKS, 1.6, 4, 12000, 32768)]

    def list_projects(self):
        return [{"name": "web-api"}, {"name": "website"}]


async def draw():
    import fleet_tui
    app = fleet_tui.FleetTuiApp(client=Client(), projects_file=os.devnull, refresh=60.0,
                                ascii_only=False, apply_fn=lambda tid: (0, ""),
                                log_reader=lambda tid, aid=None: [], clock=lambda: NOW)
    async with app.run_test(size=(130, 30)) as pilot:
        await pilot.pause(1)
        chip = list(app.query("TaskChip"))[1]
        await pilot.click(chip)
        await pilot.pause(0.5)
        # Yellow text on the orange selection is hard to read in a small picture.
        chip.styles.background = "#333333"
        await pilot.pause(0.2)
        svg = app.export_screenshot(title="fleet tui")
    (HERE / "dashboard.svg").write_text(
        "\n".join(line.rstrip() for line in svg.splitlines()) + "\n", encoding="utf-8")


if __name__ == "__main__":
    # Nothing here reads or changes the settings and cache of the real dashboard.
    with tempfile.TemporaryDirectory() as home:
        for name in [n for n in os.environ if n.startswith("FLEET_")]:
            del os.environ[name]
        os.environ.update(HOME=home, FLEET_TUI_CACHE_DIR=home, FLEET_TUI_IMAGES="0")
        asyncio.run(draw())
