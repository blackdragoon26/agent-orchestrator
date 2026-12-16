#!/usr/bin/env python3
"""Validate the worker registry and guardrail exclusions."""

import json
import posixpath
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent
NUMBER = (int, float)
RESET_TYPES = ("rolling", "credits", "plan")
WORKER_ROLES = ("work", "review")


def check_object(value, location, problems, *, required, optional=None, allow_extra=True):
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

    if not allow_extra:
        for key in value:
            if key not in fields:
                problems.append(f"{location}.{key}: unknown key")
    return True


def check_positive(value, location, problems, types=NUMBER):
    if type(value) in types and value <= 0:
        problems.append(f"{location}: must be greater than zero")


def check_worker_file(value, location, problems, root):
    if not isinstance(value, str):
        return

    path = Path(value)
    if path.is_absolute():
        problems.append(f"{location}: expected a file path relative to the root")
        return

    try:
        exists = (root / path).is_file()
    except (OSError, ValueError) as error:
        problems.append(f"{location}: could not check the file: {error}")
    else:
        if not exists:
            problems.append(f"{location}: file does not exist: {value!r}")


def check_auth_check(value, location, problems):
    """auth_check is an argv list: a non-empty list of non-empty strings."""
    if not isinstance(value, list) or not value:
        problems.append(f"{location}: expected a non-empty list of non-empty strings")
        return
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item:
            problems.append(f"{location}[{index}]: expected a non-empty string")


def check_roles(value, location, problems):
    """roles is a non-empty list naming the capabilities a provider serves."""
    if not isinstance(value, list) or not value:
        problems.append(f"{location}: expected a non-empty list of roles")
        return
    for index, role in enumerate(value):
        if role not in WORKER_ROLES:
            problems.append(f"{location}[{index}]: expected one of {', '.join(WORKER_ROLES)}")


def is_review_only(worker):
    """A provider that reviews and never writes: the registry says so with
    ``roles: ["review"]``, and it has no worker adapter at all (claude)."""
    return isinstance(worker, dict) and list(worker.get("roles") or []) == ["review"]


def check_reset(reset, location, problems):
    required = {"type": str}
    optional = {"window_hours": NUMBER, "est_calls": int, "note": str}
    reset_type = reset.get("type")
    if reset_type == "rolling":
        required["window_hours"] = optional.pop("window_hours")

    check_object(reset, location, problems, required=required,
                 optional=optional, allow_extra=False)
    if isinstance(reset_type, str) and reset_type not in RESET_TYPES:
        problems.append(f"{location}.type: expected one of {', '.join(RESET_TYPES)}")
    check_positive(reset.get("window_hours"), f"{location}.window_hours", problems)
    check_positive(reset.get("est_calls"), f"{location}.est_calls", problems, (int,))


def check_workers(config, location, problems, root):
    if not check_object(
        config, location, problems,
        required={"workers": list}, optional={"claude": dict},
    ):
        return

    workers = config.get("workers")
    if isinstance(workers, list):
        names = set()
        for index, worker in enumerate(workers):
            worker_location = f"{location}.workers[{index}]"
            # A review-only provider has no worker adapter (claude is the
            # critic and never a writer), so it needs a review one instead.
            review_only = is_review_only(worker)
            required = {"name": str, "reset": dict}
            required["review" if review_only else "worker"] = str
            if not check_object(
                worker, worker_location, problems,
                required=required,
                optional={"enabled": bool, "weight": NUMBER, "drain": bool,
                          "fallback": bool, "roles": list,
                          "worker": str,
                          "review": str, "bin": str, "cmd": str, "note": str,
                          "auth_check": list},
                allow_extra=False,
            ):
                continue

            if "roles" in worker:
                check_roles(worker["roles"], f"{worker_location}.roles", problems)
            if review_only and "worker" in worker:
                problems.append(f"{worker_location}.worker: a review-only provider "
                                "serves no work, so it must have no worker adapter")
            if review_only and worker.get("drain") is True:
                problems.append(f"{worker_location}.drain: a review-only provider "
                                "takes no work, so it cannot drain")

            if "auth_check" in worker:
                check_auth_check(worker["auth_check"], f"{worker_location}.auth_check", problems)

            if worker.get("drain") is True and worker.get("fallback") is True:
                problems.append(f"{worker_location}.fallback: cannot be true when drain is true")

            name = worker.get("name")
            if isinstance(name, str):
                if name in names:
                    problems.append(f"{worker_location}.name: duplicate name {name!r}")
                names.add(name)

            for key in ("worker", "review"):
                check_worker_file(worker.get(key), f"{worker_location}.{key}", problems, root)
            check_positive(worker.get("weight"), f"{worker_location}.weight", problems)

            reset = worker.get("reset")
            if isinstance(reset, dict):
                check_reset(reset, f"{worker_location}.reset", problems)

    claude = config.get("claude")
    if isinstance(claude, dict):
        check_object(
            claude, f"{location}.claude", problems,
            required={"cmd": str}, optional={"note": str},
        )


def check_exclusions(config, location, problems):
    if not check_object(
        config, location, problems,
        required={"paths": list, "processes": list},
        optional={"placeholders": list, "note": str},
    ):
        return

    for key in ("paths", "processes"):
        entries = config.get(key)
        if not isinstance(entries, list):
            continue
        for index, entry in enumerate(entries):
            entry_location = f"{location}.{key}[{index}]"
            if not isinstance(entry, str):
                problems.append(f"{entry_location}: expected a string")
            elif key == "paths" and not (posixpath.isabs(entry) or entry.startswith("~/")):
                problems.append(f"{entry_location}: expected an absolute path or a path starting with ~/")

    placeholders = config.get("placeholders")
    if isinstance(placeholders, list):
        for index, placeholder in enumerate(placeholders):
            check_object(
                placeholder, f"{location}.placeholders[{index}]", problems,
                required={"label": str, "path": str, "note": str},
            )


def reject_constant(value):
    raise ValueError(f"invalid JSON constant {value}")


def validate(root=None):
    root = ROOT if root is None else Path(root)
    problems = []
    workers_file = "config/workers.json"
    for filename in (workers_file, "config/exclusions.json"):
        try:
            source = (root / filename).read_text(encoding="utf-8")
            config = json.loads(source, parse_constant=reject_constant)
        except FileNotFoundError:
            problems.append(f"{filename}: file is missing")
        except json.JSONDecodeError as error:
            problems.append(f"{filename}:{error.lineno}:{error.colno}: {error.msg}")
        except (OSError, ValueError, RecursionError) as error:
            problems.append(f"{filename}: {error}")
        else:
            if filename == workers_file:
                check_workers(config, filename, problems, root)
            else:
                check_exclusions(config, filename, problems)
    return problems


def main(root=None):
    problems = validate(root)
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
