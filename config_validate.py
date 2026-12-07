#!/usr/bin/env python3
"""Validate the worker registry and guardrail exclusions."""

import json
import posixpath
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent


def check_object(value, location, problems, *, required, optional=None):
    if not isinstance(value, dict):
        problems.append(f"{location}: expected an object")
        return False

    for key in required:
        if key not in value:
            problems.append(f"{location}.{key}: required key is missing")

    fields = {**required, **(optional or {})}
    for key, expected in fields.items():
        if key not in value:
            continue
        types = expected if isinstance(expected, tuple) else (expected,)
        if type(value[key]) not in types:
            names = " or ".join(kind.__name__ for kind in types)
            problems.append(f"{location}.{key}: expected {names}")
    return True


def check_workers(config, location, problems):
    if not check_object(
        config, location, problems,
        required={"workers": list}, optional={"claude": dict},
    ):
        return

    workers = config.get("workers")
    if isinstance(workers, list):
        for index, worker in enumerate(workers):
            worker_location = f"{location}.workers[{index}]"
            if not check_object(
                worker, worker_location, problems,
                required={"name": str, "adapter": str, "reset": dict},
                optional={"enabled": bool, "weight": (int, float)},
            ):
                continue

            reset = worker.get("reset")
            if isinstance(reset, dict):
                required = {"type": str}
                if reset.get("type") == "rolling":
                    required["window_hours"] = (int, float)
                check_object(
                    reset, f"{worker_location}.reset", problems,
                    required=required,
                    optional={"window_hours": (int, float), "note": str},
                )

    claude = config.get("claude")
    if isinstance(claude, dict):
        check_object(
            claude, f"{location}.claude", problems,
            required={"cmd": str}, optional={"note": str},
        )


def check_exclusions(config, location, problems):
    # The guardrails roadmap calls for absolute prefixes and process patterns.
    fields = {"path_prefixes": list, "process_patterns": list}
    if not check_object(config, location, problems, required=fields):
        return

    for key in fields:
        entries = config.get(key)
        if not isinstance(entries, list):
            continue
        for index, entry in enumerate(entries):
            entry_location = f"{location}.{key}[{index}]"
            if not isinstance(entry, str):
                problems.append(f"{entry_location}: expected a string")
            elif key == "path_prefixes" and not posixpath.isabs(entry):
                problems.append(f"{entry_location}: expected an absolute path")


def reject_constant(value):
    raise ValueError(f"invalid JSON constant {value}")


def main():
    problems = []
    checks = (
        ("config/workers.json", check_workers),
        ("config/exclusions.json", check_exclusions),
    )
    for filename, check in checks:
        try:
            source = (ROOT / filename).read_text(encoding="utf-8")
            config = json.loads(source, parse_constant=reject_constant)
        except FileNotFoundError:
            problems.append(f"{filename}: file is missing")
        except json.JSONDecodeError as error:
            problems.append(f"{filename}:{error.lineno}:{error.colno}: {error.msg}")
        except (OSError, ValueError, RecursionError) as error:
            problems.append(f"{filename}: {error}")
        else:
            check(config, filename, problems)

    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
