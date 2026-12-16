#!/usr/bin/env python3
"""One Vibe run under a single hidden runaway guard, in silent chunks.

The worker and review adapters hand their Vibe invocation to this helper
instead of calling `vibe` once under a small `--max-turns`/`--max-tokens` cap:

- one guard bounds the WHOLE run, however many chunks it takes:
  `ORCH_RUNAWAY_TOKENS` (default 2000000 tokens) and `ORCH_RUNAWAY_SECONDS`
  (default 1800 seconds);
- the first chunk starts a session (`--session-id <uuid>`) in a fresh 0700
  `--output-dir`; a chunk that stops on a chunk limit (vibe exit 3, or an
  `export.json` outcome of turn_limit / token_limit / length / deadline) is
  continued silently with `vibe --resume <uuid> -p "continue"` and what is
  left of the guard, so a run never dies on a small token or turn cap;
- the loop stops cleanly when the guard trips, or after three consecutive
  chunks that spent nothing, printing one plain-words line on stderr.

Every chunk's stdout and stderr are forwarded verbatim (the review adapters'
JSON verdict still reaches the runner). Stdlib only.
"""

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid

# The hidden guard every worker and review adapter shares.
GUARD_TOKENS = 2000000
GUARD_SECONDS = 1800
# vibe's own chunk-stop outcomes: the run stopped on a limit, not on the work
# being finished, so the message may be continued.
CHUNK_STOP_REASONS = frozenset({"turn_limit", "token_limit", "price_limit",
                                "deadline", "length", "limit"})
# vibe's exit code for "stopped at a limit" (the time limit).
STOPPED_EXIT_CODES = (3,)
# Consecutive chunks that spend nothing before the loop gives up, so an empty
# loop cannot spin until the guard.
NO_PROGRESS_LIMIT = 3
# Our own hard kill after a chunk's own --time-limit, and the grace period
# after killing the process group.
HARD_KILL_GRACE = 60.0
KILL_GRACE = 5.0


def positive_int_env(name, default):
    """The env var as a positive integer, or `default` when it is not one."""
    try:
        value = int(os.environ.get(name, ""))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def guard_tokens():
    return positive_int_env("ORCH_RUNAWAY_TOKENS", GUARD_TOKENS)


def guard_seconds():
    return positive_int_env("ORCH_RUNAWAY_SECONDS", GUARD_SECONDS)


def guard_reason(max_tokens, max_seconds):
    """The one plain-words line the adapter prints when the guard trips."""
    return "stopped at runaway safety guard (%d tokens / %ds)" % (max_tokens, max_seconds)


def no_progress_reason(chunks):
    """The one plain-words line for the bounded no-progress cap."""
    return "stopped after %d chunks with no progress" % chunks


def read_export(output_dir):
    """What <output_dir>/export.json says about one chunk, as
    {"outcome": str|None, "tokens": int}: the stop outcome when it is text and
    the tokens the chunk spent (cumulative prompt + completion). Missing or
    unreadable exports mean 0 tokens and no outcome, never an exception."""
    try:
        with open(os.path.join(output_dir, "export.json"), encoding="utf-8") as handle:
            doc = json.load(handle)
    except (OSError, UnicodeDecodeError, ValueError):
        return {"outcome": None, "tokens": 0}
    if not isinstance(doc, dict):
        return {"outcome": None, "tokens": 0}
    outcome = doc.get("outcome")
    if not isinstance(outcome, str) or not outcome:
        outcome = None
    return {"outcome": outcome, "tokens": _usage_tokens(doc.get("usage"))}


def _usage_tokens(usage):
    """The token count of one usage dict: total_tokens, else input + output,
    else 0 (never a bool, never a string)."""
    if not isinstance(usage, dict):
        return 0
    total = usage.get("total_tokens")
    if isinstance(total, int) and not isinstance(total, bool):
        return max(0, total)
    parts = 0
    for key in ("input_tokens", "output_tokens"):
        value = usage.get(key)
        if not isinstance(value, int) or isinstance(value, bool):
            return 0
        parts += max(0, value)
    return parts


def chunk_stopped(exit_code, outcome):
    """True when one chunk ended on a limit rather than on the work being
    finished: vibe's exit 3, or a chunk-stop outcome in the export."""
    return exit_code in STOPPED_EXIT_CODES or outcome in CHUNK_STOP_REASONS


def decide(exit_code, outcome, chunk_tokens, used_tokens, elapsed, max_tokens,
           max_seconds, no_progress):
    """One loop decision after one chunk.

    `used_tokens` and `no_progress` are the loop's state before the chunk.
    Returns (action, used_tokens, no_progress, reason): action is "done" (the
    chunk finished the work: pass its exit code through), "continue" (silent
    auto-continue) or "stop" (the reason is the plain-words line to print).
    """
    used = used_tokens + max(0, chunk_tokens)
    if not chunk_stopped(exit_code, outcome):
        return "done", used, 0, None
    no_progress = 0 if chunk_tokens > 0 else no_progress + 1
    if used >= max_tokens or elapsed >= max_seconds:
        return "stop", used, no_progress, guard_reason(max_tokens, max_seconds)
    if no_progress >= NO_PROGRESS_LIMIT:
        return "stop", used, no_progress, no_progress_reason(no_progress)
    return "continue", used, no_progress, None


def build_argv(args, resume, session_id, output_dir, max_tokens, max_seconds):
    """The argv of one chunk: a create call on the first chunk, a
    `--resume <session>` call on every later one. The prompt of a continued
    chunk is the continue prompt; --workdir/--model/--max-price/--thinking and
    the approval flags are decided by the create call only."""
    exe = args.vibe
    argv = [exe]
    if resume:
        argv += ["-p", args.continue_prompt, "--resume", session_id]
    else:
        if args.prompt_file is not None:
            argv += ["--prompt-file", args.prompt_file]
        else:
            argv += ["-p", args.prompt]
        argv += ["--session-id", session_id, "--workdir", args.workdir]
        if args.model:
            argv += ["--model", args.model]
        if args.max_price:
            argv += ["--max-price", args.max_price]
        if args.thinking:
            argv += ["--thinking", args.thinking]
        if args.trust:
            argv.append("--trust")
        if args.auto_approve:
            argv.append("--auto-approve")
    argv += ["--output", args.output, "--output-dir", output_dir,
             "--max-tokens", str(max_tokens), "--time-limit", str(max_seconds)]
    return argv


def _kill_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


def run_chunk(argv, workdir, max_seconds):
    """Run one vibe chunk, forward its output verbatim and return its exit
    code. A chunk that outlives its own --time-limit plus the grace period is
    killed as a process group (124), so a wedged CLI cannot hold the loop."""
    try:
        proc = subprocess.Popen(
            argv, cwd=workdir, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, errors="replace", start_new_session=True)
    except OSError as error:
        sys.stderr.write("%s: %s\n" % (argv[0], error.strerror or error))
        return 127 if isinstance(error, FileNotFoundError) else 126
    try:
        out, err = proc.communicate(timeout=max_seconds + HARD_KILL_GRACE)
        code = proc.returncode
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        try:
            out, err = proc.communicate(timeout=KILL_GRACE)
        except subprocess.TimeoutExpired:
            out, err = "", ""
        code = 124
    if out:
        sys.stdout.write(out)
        sys.stdout.flush()
    if err:
        sys.stderr.write(err)
        sys.stderr.flush()
    return code


def run(args):
    """Drive the chunks under one guard and return the adapter's exit code."""
    max_tokens = (guard_tokens() if args.guard_tokens is None else args.guard_tokens)
    max_seconds = (guard_seconds() if args.guard_seconds is None else args.guard_seconds)
    session_id = str(uuid.uuid4())
    root = tempfile.mkdtemp(prefix="vibe-chunks-", dir=os.environ.get("TMPDIR") or None)
    os.chmod(root, 0o700)
    started = time.monotonic()
    used = 0
    no_progress = 0
    chunk = 0
    try:
        while True:
            elapsed = int(time.monotonic() - started)
            left_tokens = max_tokens - used
            left_seconds = max_seconds - elapsed
            if left_tokens <= 0 or left_seconds <= 0:
                sys.stderr.write(guard_reason(max_tokens, max_seconds) + "\n")
                sys.stderr.flush()
                return 1
            chunk += 1
            # A fresh 0700 directory per chunk: no run can read the export a
            # previous chunk wrote, and nothing lands in the worktree.
            output_dir = os.path.join(root, "chunk-%d" % chunk)
            os.makedirs(output_dir, mode=0o700, exist_ok=True)
            os.chmod(output_dir, 0o700)
            argv = build_argv(args, chunk > 1, session_id, output_dir,
                              left_tokens, left_seconds)
            code = run_chunk(argv, args.workdir, left_seconds)
            info = read_export(output_dir)
            action, used, no_progress, reason = decide(
                code, info["outcome"], info["tokens"], used,
                int(time.monotonic() - started), max_tokens, max_seconds,
                no_progress)
            if action == "done":
                return code
            if action == "stop":
                sys.stderr.write(reason + "\n")
                sys.stderr.flush()
                return 1
    finally:
        shutil.rmtree(root, ignore_errors=True)


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="Run one Vibe run as many chunks under a single hidden "
                    "runaway guard.")
    parser.add_argument("--vibe", default="vibe")
    parser.add_argument("--workdir", required=True)
    prompt = parser.add_mutually_exclusive_group(required=True)
    prompt.add_argument("--prompt")
    prompt.add_argument("--prompt-file")
    parser.add_argument("--continue-prompt", default="continue")
    parser.add_argument("--model")
    parser.add_argument("--max-price")
    parser.add_argument("--thinking", default="high")
    parser.add_argument("--output", default="text")
    parser.add_argument("--trust", action="store_true")
    parser.add_argument("--auto-approve", action="store_true")
    parser.add_argument("--guard-tokens", type=int)
    parser.add_argument("--guard-seconds", type=int)
    args = parser.parse_args(argv)
    for name in ("guard_tokens", "guard_seconds"):
        value = getattr(args, name)
        if value is not None and value <= 0:
            parser.error("--%s must be positive" % name.replace("_", "-"))
    return args


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["guard"]:
        # The guard numbers the shell adapters need (agy/codex take them as a
        # plain timeout), from the one place that validates them.
        print("%d %d" % (guard_tokens(), guard_seconds()))
        return 0
    return run(parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
