"""Check fleet path and process exclusions."""

import json
import os
from fnmatch import fnmatch
from pathlib import Path


DEFAULT_EXCLUSIONS = Path(__file__).resolve().parent / "config" / "exclusions.json"
_CONFIG_ERRORS = (OSError, ValueError, RecursionError)


def _reject_json_constant(value):
    raise ValueError(f"invalid JSON constant {value}")


def load_exclusions(path=None) -> dict:
    """Read the selected config, raising if it cannot be loaded or validated."""
    if path is None:
        path = os.environ.get("FLEET_EXCLUSIONS", DEFAULT_EXCLUSIONS)
    with open(os.path.expanduser(path), encoding="utf-8") as source:
        config = json.load(source, parse_constant=_reject_json_constant)

    if not isinstance(config, dict):
        raise ValueError(f"{path}: expected an exclusions object")
    for key in ("paths", "processes"):
        entries = config.get(key)
        if not isinstance(entries, list) or not all(isinstance(entry, str) for entry in entries):
            raise ValueError(f"{path}: {key!r} must be a list of strings")
    return config


def _resolve_path(path):
    return os.path.realpath(os.path.expanduser(os.fsdecode(path)))


def _path_exclusion_reason(path):
    try:
        config = load_exclusions()
    except _CONFIG_ERRORS as error:
        return f"The exclusions configuration is unavailable or invalid ({error})"

    try:
        resolved_path = _resolve_path(path)
        for rule in config["paths"]:
            resolved_rule = _resolve_path(rule)
            if os.path.commonpath((resolved_path, resolved_rule)) == resolved_rule:
                return f"It matches exclusion rule {rule!r}"
    except (OSError, ValueError, RecursionError) as error:
        return f"Could not resolve the path or exclusion rule ({error})"
    return None


def is_excluded_path(path) -> bool:
    return _path_exclusion_reason(path) is not None


def assert_allowed(path) -> None:
    reason = _path_exclusion_reason(path)
    if reason is not None:
        raise PermissionError(f"Path {os.fspath(path)!r} is excluded. {reason}.")


def is_excluded_process(name) -> bool:
    """Match name against the configured 'processes' patterns.

    Fails closed: if load_exclusions raises for any reason (missing file,
    unreadable, invalid JSON, wrong shape), every process name is treated
    as excluded. Only Exception is caught, so KeyboardInterrupt/SystemExit
    still propagate.
    """
    try:
        config = load_exclusions()
    except Exception:
        return True
    return any(fnmatch(name, pattern) for pattern in config["processes"])


if __name__ == "__main__":
    for path in ("/etc", "/etcetera", "~/Job", "fleet.py"):
        print(f"{path}: {'excluded' if is_excluded_path(path) else 'allowed'}")
