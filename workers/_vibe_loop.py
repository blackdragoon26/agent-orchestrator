#!/usr/bin/env python3
"""One Vibe run under a single hidden runaway guard, in silent chunks.

The worker and review adapters hand their Vibe invocation to this helper
instead of calling `vibe` once under a small `--max-turns`/`--max-tokens` cap:

- one guard bounds the WHOLE run, however many chunks it takes:
  `ORCH_RUNAWAY_TOKENS` and `ORCH_RUNAWAY_SECONDS` (default 1800 seconds).
  The token half counts NEW tokens only -- output plus the input that was NOT
  served from the provider's prompt cache. Without an explicit
  `ORCH_RUNAWAY_TOKENS` the budget scales with the active model's context
  window (`ORCH_CONTEXT_TOKENS` times four, floored at 2000000 and capped at
  16000000), so a long-context model reading many files over a warm prompt
  cache does not trip it; the cached prompt reads are reported, never charged;
- the first chunk starts a session (`--session-id <uuid>`) in a fresh 0700
  `--output-dir`; a chunk that stops on a chunk limit (vibe exit 3, or an
  `export.json` outcome of turn_limit / token_limit / length / deadline) is
  continued silently with `vibe --resume <uuid> -p "continue"` and what is
  left of the guard, so a run never dies on a small token or turn cap;
- a `--max-price` cap is never bypassed: `price_limit` is not a continue-able
  chunk stop, and every resumed chunk carries what is left of the cap;
- the loop stops cleanly when the guard trips, or after three consecutive
  chunks that spent nothing, printing one plain-words line on stderr.
- SIGTERM/SIGINT are forwarded to the active chunk's process group (its own
  session), so a killed loop never leaves an orphaned `vibe` editing the
  worktree; the temp `vibe-chunks-*` directory is removed on every exit.

Every chunk inherits this helper's stdout and stderr, so the model's output
(and the review adapters' JSON verdict) streams straight through to the runner:
no pipe buffering, no lost tail on a kill. Stdlib only.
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

# The hidden guard every worker and review adapter shares. The token half counts
# NEW tokens only -- output plus the input that was not served from the
# provider's prompt cache. A cached prompt read is re-sent on every tool turn of
# a long run and is billed far more cheaply, so charging it would end a healthy
# run that had barely started editing.
GUARD_TOKENS = 2000000
GUARD_SECONDS = 1800
# The default token budget scales with the active model's context window: a run
# may spend this many context windows' worth of NEW tokens (cached reads are not
# charged, so this is already generous), never below the floor and never above
# the ceiling. The floor is the guard's long-standing flat default, so a model
# whose window is unknown or small keeps exactly the budget it had before.
# These four numbers are fleet_ai_config's (RUNAWAY_TOKEN_MULTIPLIER,
# RUNAWAY_TOKEN_FLOOR, RUNAWAY_TOKEN_CEILING, DEFAULT_CONTEXT_WINDOW): this
# helper runs under `python3 -I` and cannot import that module, so test_ai_config
# and test_vibe_loop assert the two agree.
RUNAWAY_TOKEN_MULTIPLIER = 4
RUNAWAY_TOKEN_FLOOR = GUARD_TOKENS
RUNAWAY_TOKEN_CEILING = 16000000
# The context window assumed when the active model's is unknown or unset
# (ORCH_CONTEXT_TOKENS): 128k, the smallest window of any supported model.
DEFAULT_CONTEXT_TOKENS = 131072
# The first words of the guard's one plain-words stop line. runner.py's
# _RUNAWAY_GUARD_RE matches them to name the stop reason, so they do not change.
GUARD_STOP_PREFIX = "stopped at runaway safety guard"
# vibe's own chunk-stop outcomes: the run stopped on a limit, not on the work
# being finished, so the message may be continued. `price_limit` is NOT one of
# them: a resumed chunk carries --max-price like the first one, but a spend cap
# the operator set must end the run instead of quietly buying a second chunk.
CHUNK_STOP_REASONS = frozenset({"turn_limit", "token_limit", "deadline", "length",
                                "limit"})
# The stop outcome of the operator's own spend cap.
PRICE_STOP_REASON = "price_limit"
# vibe's exit code for "stopped at a limit" (the time limit).
STOPPED_EXIT_CODES = (3,)
# Our exit code for "the chunk outlived its own --time-limit plus the grace".
HARD_KILL_EXIT = 124
# Consecutive chunks that spend nothing before the loop gives up, so an empty
# loop cannot spin until the guard.
NO_PROGRESS_LIMIT = 3
# Our own hard kill after a chunk's own --time-limit, and the grace period
# after killing a process group.
HARD_KILL_GRACE = 60.0
KILL_GRACE = 5.0

# The chunk running right now, so a termination signal can reach its process
# group (it runs in its own session and would otherwise outlive us).
_ACTIVE = {"proc": None}
_TERM_SIGNALS = (signal.SIGTERM, signal.SIGINT)


def positive_int_env(name, default):
    """The env var as a positive integer, or `default` when it is not one."""
    try:
        value = int(os.environ.get(name, ""))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def guard_tokens():
    return guard_settings()[0]


def guard_seconds():
    return positive_int_env("ORCH_RUNAWAY_SECONDS", GUARD_SECONDS)


def runaway_budget(context_window_tokens=None):
    """The default new-token budget for one model context: RUNAWAY_TOKEN_MULTIPLIER
    context windows of new tokens, clamped to [RUNAWAY_TOKEN_FLOOR,
    RUNAWAY_TOKEN_CEILING]. A missing, zero or unusable window means
    DEFAULT_CONTEXT_TOKENS, which lands on the floor: an unknown model gets the
    old flat budget rather than an unbounded one."""
    try:
        window = int(context_window_tokens or 0)
    except (TypeError, ValueError):
        window = 0
    if window <= 0:
        window = DEFAULT_CONTEXT_TOKENS
    return min(RUNAWAY_TOKEN_CEILING,
               max(RUNAWAY_TOKEN_FLOOR, window * RUNAWAY_TOKEN_MULTIPLIER))


def guard_settings():
    """The run's (new-token budget, the context window it was scaled from).

    Precedence: an explicit ORCH_RUNAWAY_TOKENS wins exactly as it is (and the
    second value is None, because nothing was scaled); otherwise the budget
    scales with ORCH_CONTEXT_TOKENS, whose absence means the default context
    window -- the second value is then None too, so the guard line only mentions
    the scaling when the operator really named a context.
    """
    override = positive_int_env("ORCH_RUNAWAY_TOKENS", 0)
    if override:
        return override, None
    window = positive_int_env("ORCH_CONTEXT_TOKENS", 0)
    return runaway_budget(window), (window or None)


def guard_reason(max_tokens, max_seconds, context_window_tokens=None):
    """The one plain-words line the adapter prints when the guard trips: the
    effective limit, that it is counted in NEW tokens (uncached input plus
    output, never a cached prompt read) and, when the default was scaled from a
    model's context window, which one."""
    parts = ["%d new tokens: uncached input + output" % max_tokens]
    if context_window_tokens:
        parts.append("scaled from a %d-token context" % context_window_tokens)
    return "%s (%s / %ds)" % (GUARD_STOP_PREFIX, "; ".join(parts), max_seconds)


def no_progress_reason(chunks):
    """The one plain-words line for the bounded no-progress cap."""
    return "stopped after %d chunks with no progress" % chunks


def price_reason(max_price=None):
    """The one plain-words line when the operator's spend cap ends the run."""
    if max_price:
        return "stopped at the price cap (--max-price %s)" % max_price
    return "stopped at the price cap (--max-price)"


def read_export(output_dir):
    """What <output_dir>/export.json says about one chunk, as
    {"outcome": str|None, "tokens": int, "cached": int, "total": int,
    "cost": float}: the stop outcome when it is text, the NEW tokens the chunk
    spent (uncached input + output of THIS chunk), the cached prompt tokens it
    read (reported for the operator, never charged to the guard), the total the
    provider reported and the cost in dollars. Missing or unreadable exports
    mean 0 everywhere and no outcome, never an exception."""
    try:
        with open(os.path.join(output_dir, "export.json"), encoding="utf-8") as handle:
            doc = json.load(handle)
    except (OSError, UnicodeDecodeError, ValueError):
        return {"outcome": None, "tokens": 0, "cached": 0, "total": 0, "cost": 0.0}
    if not isinstance(doc, dict):
        return {"outcome": None, "tokens": 0, "cached": 0, "total": 0, "cost": 0.0}
    outcome = doc.get("outcome")
    if not isinstance(outcome, str) or not outcome:
        outcome = None
    usage = doc.get("usage")
    total = _usage_int(usage, "total_tokens")
    return {"outcome": outcome, "tokens": new_tokens(usage),
            "cached": cached_tokens(usage) or 0,
            "total": 0 if total is _MISSING or total is None else total,
            "cost": _cost_usd(doc.get("cost_usd"))}


# A sentinel for "the usage block does not state this figure at all", which is
# not the same as stating a zero.
_MISSING = object()

# The cache figures a usage block may report, split by what they mean for the
# prompt figure stated beside them:
# * a *details* figure (OpenAI/Mistral shapes, and Vibe's own normalised
#   `cached_tokens`) is a SUBSET of the prompt count, so the fresh input is
#   prompt - cached;
# * a bare `cache_read_*` figure (Anthropic's shape) is a SEPARATE counter that
#   the prompt count already excludes, so nothing is subtracted from it.
CACHED_SUBSET_PATHS = (("cached_tokens",), ("cached_input_tokens",),
                       ("prompt_tokens_details", "cached_tokens"),
                       ("input_tokens_details", "cached_tokens"))
CACHED_SEPARATE_PATHS = (("cache_read_input_tokens",), ("cache_read_tokens",))


def _usage_int(usage, key):
    """One usage field as a non-negative count: `_MISSING` when the block does
    not state it (or states null), None when it states something that is not a
    count at all."""
    if not isinstance(usage, dict):
        return _MISSING
    value = usage.get(key)
    if value is None:
        return _MISSING
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return max(0, value)


def _first_usage_int(usage, *keys):
    """The first of `keys` the block states: `_MISSING` when it states none."""
    for key in keys:
        value = _usage_int(usage, key)
        if value is not _MISSING:
            return value
    return _MISSING


def _cached_from(usage, paths):
    """The largest readable cache figure among `paths` (a zero counts as stated
    and is kept as 0), or None when the block states no readable figure."""
    found = None
    for path in paths:
        value = usage
        for key in path:
            value = value.get(key) if isinstance(value, dict) else _MISSING
            if value is _MISSING:
                break
        if not isinstance(value, int) or isinstance(value, bool):
            continue
        # Two spellings of one figure never disagree; the larger keeps a partial
        # one from charging tokens that really were cached.
        found = max(found or 0, max(0, value))
    return found


def cached_tokens(usage):
    """The prompt tokens the provider served from its cache, or None when the
    usage states no cache figure at all."""
    subset = _cached_from(usage, CACHED_SUBSET_PATHS)
    separate = _cached_from(usage, CACHED_SEPARATE_PATHS)
    if subset is None or separate is None:
        return subset if separate is None else separate
    return max(subset, separate)


def new_tokens(usage):
    """The tokens one usage block really spent fresh: output plus the input that
    was NOT served from the prompt cache. This is what the runaway guard counts,
    so a long run over a warm prompt cache can never trip it with tokens it did
    not spend.

    The rule, in order:
    * a subset cache figure (`cached_tokens`, `cached_input_tokens`,
      `prompt_tokens_details.cached_tokens`,
      `input_tokens_details.cached_tokens`) means the prompt count includes it:
      fresh input = prompt - cached, clamped to >= 0 for a provider that reports
      the two inconsistently;
    * a separate cache figure (`cache_read_input_tokens`, `cache_read_tokens`)
      is reported beside an already-uncached prompt: the prompt count is charged
      as it stands, and only a total_tokens figure (which counts the cache read)
      subtracts it;
    * with no cache figure at all, an explicit total_tokens is charged as it
      stands -- the provider gave no breakdown, so nothing is known to be cached
      -- and prompt + output is charged when there is no total either.
    A figure that is stated but is not a token count makes the block unreadable
    (0), never an exception.
    """
    if not isinstance(usage, dict):
        return 0
    prompt = _first_usage_int(usage, "input_tokens", "prompt_tokens")
    output = _first_usage_int(usage, "output_tokens", "completion_tokens")
    total = _first_usage_int(usage, "total_tokens")
    if prompt is None or output is None or total is None:
        return 0
    if output is _MISSING:
        output = 0
    subset = _cached_from(usage, CACHED_SUBSET_PATHS)
    separate = _cached_from(usage, CACHED_SEPARATE_PATHS)
    if subset is not None:
        if prompt is not _MISSING:
            return max(0, prompt - subset) + output
        if total is not _MISSING:
            return max(0, total - subset)
        return output
    if separate is not None:
        if prompt is not _MISSING:
            return prompt + output
        if total is not _MISSING:
            return max(0, total - separate)
        return output
    if prompt is not _MISSING:
        return prompt + output
    if total is not _MISSING:
        return total
    return output


def _cost_usd(value):
    """The cost of one chunk as a non-negative float; anything else is 0.0."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return max(0.0, float(value))


def chunk_stopped(exit_code, outcome):
    """True when one chunk ended on a limit rather than on the work being
    finished: vibe's exit 3, or a chunk-stop outcome in the export."""
    return exit_code in STOPPED_EXIT_CODES or outcome in CHUNK_STOP_REASONS


def decide(exit_code, outcome, chunk_tokens, used_tokens, elapsed, max_tokens,
           max_seconds, no_progress, price_cap=None, context_window_tokens=None):
    """One loop decision after one chunk.

    `chunk_tokens` is what the chunk spent in NEW tokens (uncached input plus
    output: see new_tokens), `used_tokens` and `no_progress` are the loop's state
    before the chunk. Returns (action, used_tokens, no_progress, reason): action
    is "done" (the chunk finished the work: pass its exit code through),
    "continue" (silent auto-continue) or "stop" (the reason is the plain-words
    line to print). A chunk that stopped at the operator's `--max-price` cap
    always stops the loop: continuing it would spend past the cap.
    """
    used = used_tokens + max(0, chunk_tokens)
    if price_cap is not None and outcome == PRICE_STOP_REASON:
        return "stop", used, no_progress, price_reason(format_price(price_cap))
    if not chunk_stopped(exit_code, outcome):
        return "done", used, 0, None
    no_progress = 0 if chunk_tokens > 0 else no_progress + 1
    if used >= max_tokens or elapsed >= max_seconds:
        return ("stop", used, no_progress,
                guard_reason(max_tokens, max_seconds, context_window_tokens))
    if no_progress >= NO_PROGRESS_LIMIT:
        return "stop", used, no_progress, no_progress_reason(no_progress)
    return "continue", used, no_progress, None


def format_price(value):
    """A money amount as the shortest plain decimal, for --max-price."""
    text = "%.6f" % max(0.0, value)
    return text.rstrip("0").rstrip(".") or "0"


def build_argv(args, resume, session_id, output_dir, max_tokens, max_seconds,
               max_price=None):
    """The argv of one chunk: a create call on the first chunk, a
    `--resume <session>` call on every later one. The prompt of a continued
    chunk is the continue prompt; --workdir/--model/--thinking are decided by
    the create call only (the CLI takes them for new sessions). The approval
    flags and --max-price go on every chunk: the CLI applies --auto-approve to
    a resumed session too, and --max-price is a cumulative cap of the run, so a
    resumed chunk must carry what is left of it instead of dropping it."""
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
        if args.thinking:
            argv += ["--thinking", args.thinking]
    price = args.max_price if max_price is None else max_price
    if price:
        argv += ["--max-price", price]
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


def _forward_termination():
    """Stop the chunk that is running now: SIGTERM to its process group, then
    SIGKILL once the short grace period passes, so `vibe` and its children
    (it runs in its own session) never outlive this process."""
    proc = _ACTIVE.get("proc")
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + KILL_GRACE
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.02)
    if proc.poll() is None:
        _kill_group(proc)


def install_signal_handlers():
    """Make SIGTERM/SIGINT stop the active chunk and leave: the SystemExit
    unwinds through run()'s finally, which removes the temp chunk directory,
    so no orphaned `vibe` and no leftover vibe-chunks-* survive."""
    def handler(signum, _frame):
        _forward_termination()
        raise SystemExit(128 + signum)

    for signum in _TERM_SIGNALS:
        signal.signal(signum, handler)


def run_chunk(argv, workdir, max_seconds):
    """Run one vibe chunk with inherited stdout/stderr (its output streams
    straight to the adapter's consumer, nothing is buffered for the whole run)
    and return its exit code. A chunk that outlives its own --time-limit plus
    the grace period is killed as a process group (124), so a wedged CLI cannot
    hold the loop."""
    try:
        proc = subprocess.Popen(
            argv, cwd=workdir, stdin=subprocess.DEVNULL, start_new_session=True)
    except OSError as error:
        sys.stderr.write("%s: %s\n" % (argv[0], error.strerror or error))
        return 127 if isinstance(error, FileNotFoundError) else 126
    _ACTIVE["proc"] = proc
    try:
        try:
            return proc.wait(timeout=max_seconds + HARD_KILL_GRACE)
        except subprocess.TimeoutExpired:
            _kill_group(proc)
            try:
                proc.wait(timeout=KILL_GRACE)
            except subprocess.TimeoutExpired:
                pass
            return HARD_KILL_EXIT
    finally:
        _ACTIVE["proc"] = None


def run(args):
    """Drive the chunks under one guard and return the adapter's exit code."""
    default_tokens, scaled_from = guard_settings()
    max_tokens = default_tokens if args.guard_tokens is None else args.guard_tokens
    if args.guard_tokens is not None and args.guard_tokens != default_tokens:
        # An explicit number that is not the scaled default is the operator's
        # own budget: the guard line must not claim it was scaled.
        scaled_from = None
    max_seconds = (guard_seconds() if args.guard_seconds is None else args.guard_seconds)
    try:
        price_cap = float(args.max_price) if args.max_price else None
    except ValueError:
        price_cap = None
    session_id = str(uuid.uuid4())
    root = tempfile.mkdtemp(prefix="vibe-chunks-", dir=os.environ.get("TMPDIR") or None)
    os.chmod(root, 0o700)
    started = time.monotonic()
    used = 0
    # Cached prompt reads, kept only so the guard line can report what it did
    # not charge: they never count towards the budget.
    cached = 0
    spent = 0.0
    no_progress = 0
    chunk = 0
    install_signal_handlers()

    def stop_line(reason):
        """The loop's last words on stderr: the reason, then -- only when it is
        the guard itself that tripped -- what was read from the prompt cache and
        left out of the budget."""
        line = reason + "\n"
        if cached and reason.startswith(GUARD_STOP_PREFIX):
            line += ("%d cached prompt tokens were read and not counted\n"
                     % cached)
        return line

    try:
        while True:
            elapsed = int(time.monotonic() - started)
            left_tokens = max_tokens - used
            left_seconds = max_seconds - elapsed
            if left_tokens <= 0 or left_seconds <= 0:
                sys.stderr.write(stop_line(
                    guard_reason(max_tokens, max_seconds, scaled_from)))
                sys.stderr.flush()
                return 1
            if price_cap is not None and spent >= price_cap:
                sys.stderr.write(price_reason(format_price(price_cap)) + "\n")
                sys.stderr.flush()
                return 1
            chunk += 1
            # A fresh 0700 directory per chunk: no run can read the export a
            # previous chunk wrote, and nothing lands in the worktree.
            output_dir = os.path.join(root, "chunk-%d" % chunk)
            os.makedirs(output_dir, mode=0o700, exist_ok=True)
            os.chmod(output_dir, 0o700)
            left_price = (None if price_cap is None
                          else format_price(price_cap - spent))
            argv = build_argv(args, chunk > 1, session_id, output_dir,
                              left_tokens, left_seconds, left_price)
            code = run_chunk(argv, args.workdir, left_seconds)
            if code == HARD_KILL_EXIT:
                # Our own hard kill: name the guard in plain words, so the
                # runner reports why the run ended instead of an empty exit.
                sys.stderr.write(stop_line(
                    guard_reason(max_tokens, max_seconds, scaled_from)))
                sys.stderr.flush()
                return code
            info = read_export(output_dir)
            spent += info["cost"]
            cached += info["cached"]
            action, used, no_progress, reason = decide(
                code, info["outcome"], info["tokens"], used,
                int(time.monotonic() - started), max_tokens, max_seconds,
                no_progress, price_cap=price_cap,
                context_window_tokens=scaled_from)
            if action == "done":
                return code
            if action == "stop":
                sys.stderr.write(stop_line(reason))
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
    parser.add_argument("--guard-tokens", type=int,
                        help="the run's budget in NEW tokens (uncached input + "
                             "output; default: ORCH_RUNAWAY_TOKENS, else scaled "
                             "from the model's ORCH_CONTEXT_TOKENS)")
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
