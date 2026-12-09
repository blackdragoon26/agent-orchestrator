#!/usr/bin/env python3
"""The polling loop behind `fleet_queue_cli.py watch`.

watch() does no I/O of its own: the caller injects get_status (how to read one
task's status), sleep (how to wait between polls) and clock (what local time
it is), so tests can drive the loop with fakes and never really wait.

Exit codes: 0 when the task is ready, 2 when it is escalated, rejected or
cancelled, 3 on timeout, 1 for an unknown task (404) or after 5 consecutive
transient failures.
"""

import sys

from queue_client import QueueError

READY = "ready"
FINAL = ("escalated", "rejected", "cancelled")
UNKNOWN_TASK = 404
MAX_CONSECUTIVE_FAILURES = 5


def _emit(stream, text):
    """One line on the stream, flushed, with any embedded newline removed."""
    stream.write(" ".join(str(text).split()) + "\n")
    flush = getattr(stream, "flush", None)
    if callable(flush):
        flush()


def watch(get_status, task_id, interval, timeout, out, sleep, clock):
    """Poll get_status(task_id) until the task ends; return the exit code.

    get_status(task_id) returns the task's doc (a dict with "status") and
    raises QueueError or OSError on a transient failure; a QueueError with
    status 404 means the task is unknown and ends the loop at once. interval
    and timeout are seconds; timeout <= 0 never times out. A status line
    "HH:MM:SS ID STATUS" (local time) goes to `out` on the first successful
    poll and on every status change, nothing on unchanged polls; one stderr
    line is written per transient failure. sleep(interval) waits between
    polls; clock() returns the local time as a datetime.
    """
    start = clock()
    last_status = None
    failures = 0
    while True:
        try:
            doc = get_status(task_id)
        except QueueError as error:
            if error.status == UNKNOWN_TASK:
                return 1
            failures += 1
            _emit(sys.stderr, "watch: %s" % error)
            if failures >= MAX_CONSECUTIVE_FAILURES:
                return 1
        except OSError as error:
            failures += 1
            _emit(sys.stderr, "watch: %s" % error)
            if failures >= MAX_CONSECUTIVE_FAILURES:
                return 1
        else:
            failures = 0
            status = doc.get("status") if isinstance(doc, dict) else None
            if status != last_status:
                _emit(out, "%s %s %s" % (clock().strftime("%H:%M:%S"), task_id, status))
                last_status = status
            if status == READY:
                return 0
            if status in FINAL:
                return 2
        if timeout > 0 and (clock() - start).total_seconds() >= timeout:
            _emit(out, "timeout")
            return 3
        sleep(interval)
