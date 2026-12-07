"""Offline interface for Controller-owned remote worker dispatch."""

from __future__ import annotations

from typing import TypedDict


NOT_IMPLEMENTED = "not_implemented"


class AttemptResult(TypedDict):
    """Execution fields from the local worker's exit receipt in fleet.py."""

    code: int
    stdout_tail: str
    stderr_tail: str


def list_runners() -> list[str]:
    """Return the configured always-on runner IDs from DESIGN.md.

    This static inventory carries no live availability or capability data.
    The on-demand Mac can be added when it is explicitly enabled.
    """
    return ["vivobook", "oracle-main", "oracle-worker-1"]


def run_remote(
    runner: str, repo: str, base: str, prompt: str, work_limit: int
) -> AttemptResult:
    """Dispatch one worker attempt on the selected runner.

    ``runner`` is an ID from ``list_runners()``. ``repo`` identifies the Git
    repository as configured on the runner. ``base`` is the pinned commit ID
    for a disposable checkout. ``prompt`` is the complete worker prompt as
    text. ``work_limit`` is a positive execution limit in seconds, enforced
    by the runner after preflight.

    A completed attempt returns the worker exit code and the last 6,000
    characters of each captured text stream, matching the local exit receipt.
    Use code 124 for a work timeout once the runner has verified process exit.

    The Controller-backed implementation must persist a unique attempt ID,
    runner, and launch intent before dispatch. The runner must persist
    ``start.json`` under that ID before starting the worker and treat duplicate
    requests for the same ID idempotently. After verifying exit it must persist
    ``exit.json`` with the attempt ID, timestamp, and execution result. Any
    patch and tree ID are separate artifacts tied to the attempt and pinned base.

    The Controller accepts results only for the current attempt. After a
    disconnect it reconciles the runner's receipts through poolctl by attempt
    ID before any retry. If exit remains unverified, raise ``RuntimeError``
    and leave the attempt ambiguous for reconciliation. Lease expiry alone
    leaves cancellation unconfirmed.

    The offline stub returns code 125 with ``NOT_IMPLEMENTED`` in
    ``stderr_tail``. It launches nothing and creates no receipts.
    """
    # TODO: Add the Controller-owned poolctl/SSH transport and receipt lookup.
    return {"code": 125, "stdout_tail": "", "stderr_tail": NOT_IMPLEMENTED}
