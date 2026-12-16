"""The cockpit's chat turn engine: one user message, one vibe session, no
per-message limits the user can see.

A message is *not* one vibe subprocess. The subprocess runs with chunk limits
(the server's runaway numbers), and when it stops on a chunk boundary
(``turn_limit``/``token_limit``/``length``/``deadline``) while the message is
still inside the single hidden runaway guard, the engine resumes the session
with ``continue`` and appends the new text — no synthetic user row, no limit
wording in the transcript.

Two things are transparent to the user:

* the runaway guard (default 2 000 000 tokens or 1800 s of wall clock per
  message) — when it trips, the message ends with a plain-English note instead
  of a raw ``stopped: token_limit``;
* session rollover — when the current vibe session's spend crosses the
  rollover threshold (or vibe answers a prompt-too-long error), the engine
  starts a fresh session with a bounded summary of the conversation carried
  over and a ``role="system"`` marker in the transcript.

Live step tracking lives in :class:`TurnBoard`, mirrored to
``active_turns.json`` so a TUI that leaves and re-enters (or a restarted
server) still shows ``thinking... (step N)``.

Stdlib only.
"""

import json
import os
import threading
import time
from uuid import uuid4

from fleet_ai_config import fallback_note
from fleet_cockpit_store import atomic_write_bytes, counter, user_turn_count
from fleet_cockpit_vibe import (CHUNK_STOP_REASONS, ConfirmWaits,
                                ProviderUnavailableError)

# The one hidden per-message guard. Both are far above any useful message and
# low enough that a stuck loop cannot spend the machine's whole budget.
DEFAULT_RUNAWAY_TOKENS = 2_000_000
DEFAULT_RUNAWAY_SECONDS = 1800.0
# Roll the session over with this much context headroom left for the model's
# own window (terse default, configurable).
DEFAULT_ROLLOVER_TOKENS = 140_000
# How many consecutive chunk stops that produced nothing may be continued
# before the engine gives up (a broken subprocess must not loop forever).
DEFAULT_EMPTY_CONTINUE_CAP = 2
# Absolute backstop on the number of subprocess runs inside one message.
DEFAULT_MAX_ITERATIONS = 400
# How many transparent session rollovers one message may make.
DEFAULT_MAX_ROLLOVERS = 3
# A turn entry older than this on server load is an orphan (the process that
# owned it is gone), so it is dropped instead of shown as live forever.
DEFAULT_STALE_TURN_SECONDS = 7200.0
SUMMARY_MESSAGES = 8
SUMMARY_CHARS = 2000
SUMMARY_MESSAGE_CHARS = 600
CONTINUE_PROMPT = "continue"
ACTIVE_TURNS_NAME = "active_turns.json"
ROLLOVER_MARKER = ("started a fresh session - the earlier conversation was "
                   "summarized and carried over")
SWITCH_MARKER = ("started a fresh session on the newly selected provider, model "
                 "or effort - the earlier conversation was summarized and "
                 "carried over")
GUARD_NOTE = ("I stopped this message at the safety guard after about %(tokens)s "
              "tokens and %(minutes)d minutes so one message cannot run away "
              "with the plan's budget. Nothing is lost: say \"continue\" and I "
              "will pick the work back up.")
NO_PROGRESS_NOTE = ("I stopped retrying this message: the agent ended %(count)d "
                    "times in a row without new progress. Say \"continue\" if "
                    "you want me to try again.")
STEP_TIMEOUT_NOTE = ("This step ran past the per-step time limit and had to be "
                     "stopped. Nothing is lost: say \"continue\" and I will pick "
                     "the work back up.")
STOPPED_NOTE = ("The agent stopped before finishing (%(reason)s). Say "
                "\"continue\" and I will pick the work back up.")
FAILED_NOTE = "I could not finish that turn: %(reason)s"


class ChatError(Exception):
    """A turn that cannot start: an HTTP status plus a safe one-line message
    (the server maps it onto its own HttpError)."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = int(status)
        self.message = " ".join(str(message).split())


class ChatConfig:
    """Every knob the engine honours. All values are per server, not per user
    message, and all are configurable so tests can drive them."""

    def __init__(self, runaway_tokens=DEFAULT_RUNAWAY_TOKENS,
                 runaway_seconds=DEFAULT_RUNAWAY_SECONDS,
                 rollover_tokens=DEFAULT_ROLLOVER_TOKENS,
                 empty_continue_cap=DEFAULT_EMPTY_CONTINUE_CAP,
                 max_iterations=DEFAULT_MAX_ITERATIONS,
                 max_rollovers=DEFAULT_MAX_ROLLOVERS,
                 summary_messages=SUMMARY_MESSAGES,
                 summary_chars=SUMMARY_CHARS):
        self.runaway_tokens = int(runaway_tokens)
        self.runaway_seconds = float(runaway_seconds)
        self.rollover_tokens = int(rollover_tokens)
        self.empty_continue_cap = int(empty_continue_cap)
        self.max_iterations = int(max_iterations)
        self.max_rollovers = int(max_rollovers)
        self.summary_messages = int(summary_messages)
        self.summary_chars = int(summary_chars)
        if self.runaway_tokens < 1:
            raise ValueError("runaway tokens must be positive")
        if self.runaway_seconds <= 0:
            raise ValueError("runaway seconds must be positive")
        if self.rollover_tokens < 1:
            raise ValueError("rollover tokens must be positive")
        if self.empty_continue_cap < 1:
            raise ValueError("the empty continue cap must be positive")
        if self.max_iterations < 1:
            raise ValueError("max iterations must be positive")
        if self.max_rollovers < 0:
            raise ValueError("max rollovers must not be negative")
        if self.summary_messages < 1 or self.summary_chars < 1:
            raise ValueError("the summary bounds must be positive")


def build_summary(messages, max_messages=SUMMARY_MESSAGES, max_chars=SUMMARY_CHARS,
                  per_message=SUMMARY_MESSAGE_CHARS):
    """A bounded, plain-text summary of a transcript: the last
    ``max_messages`` user/assistant rows, whitespace-collapsed, each cut to
    ``per_message`` chars, the whole kept under ``max_chars`` from the end (the
    most recent context is the part a fresh session needs)."""
    lines = []
    usable = [message for message in (messages or [])
              if isinstance(message, dict)
              and message.get("role") in ("user", "assistant")]
    for message in usable[-max_messages:]:
        role = message.get("role")
        text = " ".join(str(message.get("text") or "").split())
        if not text:
            continue
        who = "User" if role == "user" else "Assistant"
        lines.append("%s: %s" % (who, text[:per_message]))
    joined = "\n".join(lines)
    if len(joined) > max_chars:
        joined = joined[-max_chars:]
    return joined


def phase_of(entry):
    """The engine phase one streamed entry belongs to, for the live line."""
    kind = entry.get("type") if isinstance(entry, dict) else None
    if kind == "effect" or kind == "callback":
        return "tool"
    return "model"


def pid_alive(pid):
    """True when ``pid`` names a process that still exists (ours or another
    user's: a permission error means it is alive)."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def turn_view(entry):
    """A copy of one active-turn entry, or None (what the HTTP API returns)."""
    if not isinstance(entry, dict):
        return None
    view = {"thinking": bool(entry.get("thinking")),
            "step": int(entry.get("step") or 0),
            "started_at": entry.get("started_at"),
            "updated": entry.get("updated")}
    phase = entry.get("phase")
    if phase:
        view["phase"] = str(phase)
    return view


class TurnBoard:
    """Live turns, one entry per conversation id:
    ``{"thinking": True, "step": N, "started_at": ts, "updated": ts,
    "phase": "model"|"tool", "pid": owner}``.

    Every change mirrors the whole board to ``active_turns.json`` (0600,
    atomic replace) so a TUI that leaves the screen and comes back still reads
    an honest live state. An entry is only ever *live* while the server
    process that wrote it runs, so:

    * on load, an entry whose owner pid is gone (or that carries no owner at
      all) is dropped — a crashed server left those, they can never finish;
    * every read drops an entry older than ``stale_after`` too, so a wedged
      turn cannot make the screen say ``thinking...`` for two hours.
    """

    def __init__(self, path=None, clock=time.time,
                 stale_after=DEFAULT_STALE_TURN_SECONDS):
        self._lock = threading.Lock()
        self._turns = {}
        self._clock = clock
        self._stale_after = float(stale_after)
        self._pid = os.getpid()
        self.path = None if path is None else str(path)
        if self.path:
            self._load()

    # -- reading ----------------------------------------------------------

    def get(self, conversation_id):
        key = str(conversation_id)
        with self._lock:
            entry = self._turns.get(key)
            if entry is None:
                return None
            if self._expired_locked(entry, self._clock()):
                self._turns.pop(key, None)
                self._mirror_locked()
                return None
            return dict(entry)

    def __getitem__(self, conversation_id):
        entry = self.get(conversation_id)
        if entry is None:
            raise KeyError(conversation_id)
        return entry

    def __contains__(self, conversation_id):
        return self.get(conversation_id) is not None

    def snapshot(self):
        """{conversation_id: entry} for every live turn."""
        with self._lock:
            self._expire_locked(self._clock())
            return {key: dict(value) for key, value in self._turns.items()}

    def view(self, conversation_id):
        """The HTTP shape of one turn, or None when the conversation is idle."""
        return turn_view(self.get(conversation_id))

    # -- writing ----------------------------------------------------------

    def start(self, conversation_id, phase="model"):
        """Mark a turn live at step 0."""
        now = self._clock()
        with self._lock:
            self._turns[str(conversation_id)] = {
                "thinking": True, "step": 0, "started_at": now, "updated": now,
                "phase": phase or "model", "pid": self._pid}
            self._mirror_locked()

    def advance(self, conversation_id, step, phase=None):
        """Move the live step counter forward (never backwards)."""
        key = str(conversation_id)
        now = self._clock()
        with self._lock:
            entry = self._turns.get(key)
            if entry is None:
                return
            entry["step"] = max(int(entry.get("step") or 0), int(step))
            entry["thinking"] = True
            entry["updated"] = now
            if phase:
                entry["phase"] = str(phase)
            self._mirror_locked()

    def finish(self, conversation_id):
        """Clear the turn (a conversation is idle again)."""
        with self._lock:
            if self._turns.pop(str(conversation_id), None) is not None:
                self._mirror_locked()

    # -- persistence ------------------------------------------------------

    def _expired_locked(self, entry, now):
        """True when one entry is past its life: its turn cannot still run."""
        updated = entry.get("updated")
        if isinstance(updated, bool) or not isinstance(updated, (int, float)):
            return True
        return now - float(updated) > self._stale_after

    def _expire_locked(self, now):
        """Drop every entry past ``stale_after``; True when one was dropped."""
        stale = [key for key, entry in self._turns.items()
                 if self._expired_locked(entry, now)]
        for key in stale:
            self._turns.pop(key, None)
        if stale:
            self._mirror_locked()
        return bool(stale)

    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                doc = json.load(handle)
        except (OSError, UnicodeDecodeError, ValueError):
            return
        turns = doc.get("turns") if isinstance(doc, dict) else None
        if not isinstance(turns, dict):
            return
        now = self._clock()
        kept = {}
        for key, entry in turns.items():
            if not isinstance(key, str) or not isinstance(entry, dict):
                continue
            updated = entry.get("updated")
            if isinstance(updated, bool) or not isinstance(updated, (int, float)):
                continue
            if now - float(updated) > self._stale_after:
                # Orphaned: whatever owned this turn is gone.
                continue
            owner = entry.get("pid")
            if isinstance(owner, bool) or not isinstance(owner, int) or owner <= 0:
                # No owner recorded (an older server): nothing can finish it.
                continue
            if owner != self._pid and not pid_alive(owner):
                # The server process that owned this turn is dead, so its
                # worker thread died with it: the turn can never finish.
                continue
            started = entry.get("started_at")
            if isinstance(started, bool) or not isinstance(started, (int, float)):
                started = updated
            step = entry.get("step")
            if isinstance(step, bool) or not isinstance(step, (int, float)):
                step = 0
            phase = entry.get("phase")
            kept[key] = {"thinking": True, "step": int(step),
                         "started_at": float(started), "updated": float(updated),
                         "phase": str(phase) if phase else "model",
                         "pid": int(owner)}
        with self._lock:
            self._turns.update(kept)
            # Rewrite without the dropped entries: a stale line must not
            # survive a restart just because nobody finished it.
            if len(kept) != len(turns):
                self._mirror_locked()

    def _mirror_locked(self):
        if not self.path:
            return
        payload = {"turns": {key: dict(value) for key, value in self._turns.items()}}
        try:
            atomic_write_bytes(self.path, json.dumps(payload).encode("utf-8"))
        except OSError:
            # The board is a convenience mirror; an unwritable home must not
            # break the turn that is running.
            pass


class TurnRun:
    """What one finished user message produced: the stored assistant message,
    the session ids it used, and the session rollovers it made."""

    def __init__(self, message, session_ids, sessions_used, iterations, rollovers):
        self.message = message
        self.session_ids = list(session_ids)
        self.sessions_used = int(sessions_used)
        self.iterations = int(iterations)
        self.rollovers = int(rollovers)


class ChatEngine:
    """Runs one user message end to end on top of a VibeRunner.

    ``preamble(project_name, repo, is_boss=False)`` builds the context header
    injected into the first message of a conversation and into the first
    message of every rolled-over session; ``is_boss`` is True only for the one
    pinned conversation, which alone gets the admin instructions (and alone
    has the ``fleet-admin`` helper on its PATH). ``board`` is the live step
    registry the HTTP side reads.

    Swappable AI: ``resolve(project_name)`` answers the ``boss`` role's
    ``{"provider", "model", "effort"}`` for this message and
    ``runner_factory(role)`` builds the runner that serves it, so a settings
    change takes effect on the very next message with no restart.
    ``fallback`` is the role to answer with when the resolved provider cannot
    serve the turn at all (missing CLI, signed out, 429, out of quota): the
    message is re-run on it from a carried-over summary and a plain-words note
    in the transcript says so. With neither argument the engine keeps its
    single-runner behaviour exactly.
    """

    def __init__(self, store, vibe, turns_dir, preamble=None, config=None,
                 board=None, clock=time.time, waits=None, resolve=None,
                 runner_factory=None, fallback=None):
        self.store = store
        self.vibe = vibe
        self.turns_dir = str(turns_dir)
        self.preamble = (preamble if preamble is not None
                         else (lambda name, repo, is_boss=False: ""))
        self.config = config if config is not None else ChatConfig()
        self.board = board if board is not None else TurnBoard()
        self._clock = clock
        self.resolve = resolve
        self.runner_factory = runner_factory
        self.fallback = dict(fallback) if fallback else None
        # The shared confirm-wait clock: time a message spends waiting on the
        # human's y/n is the human thinking, so the hidden guard does not count
        # it (and neither does the runner's hard kill -- see confirm_budget).
        self.waits = waits if waits is not None else ConfirmWaits(clock=clock)

    # -- which provider answers this message -------------------------------

    def role_for(self, project_name):
        """The boss role for this project, or None when the server handed the
        engine no resolver (the single-runner behaviour)."""
        if self.resolve is None:
            return None
        try:
            role = self.resolve(project_name)
        except Exception:
            # Settings that no longer validate must not break the chat: the
            # engine keeps the runner it was built with.
            return None
        if not isinstance(role, dict) or not role.get("provider"):
            return None
        return role

    def runner_for(self, role):
        """The runner that serves one role (the built-in one when there is no
        factory, or when no role was resolved)."""
        if role is None or self.runner_factory is None:
            return self.vibe
        return self.runner_factory(role)

    # -- the public entry point -------------------------------------------

    def run(self, conversation_id, text):
        """Run one user message. Returns a TurnRun; raises ChatError when the
        project repo is not available and VibeFailure when the very first
        subprocess run fails before producing anything (nothing is stored)."""
        conversation = self.store.get_conversation(conversation_id)
        project = self.store.get_project(conversation["project"])
        repo = project.get("repo")
        if not repo or not os.path.isdir(repo):
            raise ChatError(409, "project repository is not available locally")
        cfg = self.config
        started = self._clock()
        user_turns = user_turn_count(conversation)
        first = user_turns == 0
        is_boss = bool(conversation.get("pinned"))
        header = (self.preamble(project["name"], repo, is_boss=is_boss)
                  if first else "")
        prompt = (header + "\n\n" + text) if header else text
        output_dir = os.path.join(self.turns_dir, conversation_id, str(user_turns + 1))
        role = self.role_for(project["name"])
        runner = self.runner_for(role)
        self.board.start(conversation_id)
        try:
            # ``text`` travels separately from ``prompt``: a rollover rebuilds
            # one clean prompt from the raw message, so the preamble and the
            # summary are never wrapped around an already-wrapped prompt.
            run = self._drive(conversation, project, repo, prompt, text,
                              output_dir, started, create=first, is_boss=is_boss,
                              role=role, runner=runner)
        finally:
            self.board.finish(conversation_id)
        # The transcript is written only now: a failure before the first
        # answer stores nothing, and a multi-chunk message is one user row.
        self.store.append_message(conversation_id, "user", text)
        if run.note:
            # A fallback or a provider switch is the user's business: one plain
            # system row, before the answer it explains, never inside it.
            self.store.append_message(conversation_id, "system", run.note)
        message, _entry = self.store.append_message(
            conversation_id, "assistant", run.reply, stopped=run.stopped,
            usage=run.usage)
        if run.tokens:
            # session_tokens takes only the part of the spend that belongs to
            # the session still current at the end of the message: a rollover
            # must never charge the fresh session with the old one's spend.
            self.store.add_usage(conversation_id, run.tokens,
                                 session_tokens=run.session_spend)
        if run.role:
            # Which provider, model and effort the conversation's session really
            # runs on now: the header and GET /v1/conversations/{id} read this,
            # so a fallback is visible instead of guessed at, and the next
            # message knows whether the stored session still matches the
            # resolved triple.
            self.store.set_session_provider(conversation_id,
                                            run.role["provider"],
                                            model=run.role.get("model"),
                                            effort=run.role.get("effort"),
                                            fallback=run.fallback)
        return TurnRun(message, run.session_ids, run.sessions_used,
                       run.iterations, run.rollovers)

    # -- the loop ---------------------------------------------------------

    def _drive(self, conversation, project, repo, prompt, raw_text, output_dir,
               started, create, is_boss=False, role=None, runner=None):
        """Run one user message over as many subprocess runs as it needs.

        ``prompt`` is what the next run receives; ``raw_text`` is the user's
        message exactly as typed, kept apart so a rollover can always rebuild
        one clean prompt (preamble + summary + message) instead of stacking a
        second preamble on top of an already-wrapped one.

        ``role``/``runner`` are the provider that should answer this message.
        A role whose provider differs from the one the stored session belongs to
        starts a fresh session on the new provider (the old session is carried
        over as a summary -- the same machinery as a rollover), and a provider
        that cannot serve the turn at all is replaced by ``self.fallback``.
        """
        cfg = self.config
        runner = self.vibe if runner is None else runner
        conversation_id = conversation["id"]
        session_id = conversation["session_id"]
        # session_tokens is the current session's spend from earlier messages;
        # session_spend is what this session spent inside this message (it
        # restarts at zero on every rollover so a rollover never re-triggers).
        session_tokens = counter(conversation, "session_tokens")
        session_spend = 0
        session_ids = [session_id]
        pieces = []
        tokens = 0
        usage = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
        steps_done = 0
        iterations = 0
        empty_runs = 0
        rollovers = 0
        # A rollover's fresh session id lives here until its first subprocess
        # run answers: only then does the store point at it, so a rollover
        # that fails leaves no permanent session swap and no marker row.
        pending_session = None
        # Why that fresh session exists ("rollover", "switch", "fallback"):
        # each one leaves a different plain-words row in the transcript.
        pending_reason = None
        active_role = dict(role) if role else None
        transcript_note = None
        fallback_used = False
        if role and not create:
            # The session on file must belong to exactly the resolved triple
            # (the role was changed since, or the previous answer came from the
            # fallback): a new session carries the conversation on from a
            # summary instead of resuming one started on another provider, on
            # another model of the same provider (vibe switched from
            # mistral-large-4-0 to deepseek-v4-1-flash-1017) or on another
            # effort, all of which a resumed session would keep.
            session_triple = (str(conversation.get("provider") or ""),
                              str(conversation.get("model") or ""),
                              str(conversation.get("effort") or ""))
            wanted_triple = (str(role.get("provider") or ""),
                             str(role.get("model") or ""),
                             str(role.get("effort") or ""))
            if session_triple[0] and session_triple != wanted_triple:
                create = True
                pending_session = str(uuid4())
                pending_reason = "switch"
                prompt = self._rollover_prompt(conversation_id, project, repo,
                                               raw_text, pieces,
                                               is_boss=is_boss)
        def finish(*args, **kwargs):
            """_result tagged with this message's provider, note and fallback."""
            kwargs.setdefault("role", active_role)
            kwargs.setdefault("transcript_note", transcript_note)
            kwargs.setdefault("fallback", fallback_used)
            return self._result(*args, **kwargs)

        while True:
            if iterations >= cfg.max_iterations:
                return finish(
                    pieces, usage, tokens, session_ids, stopped=True,
                    iterations=iterations, rollovers=rollovers,
                    session_spend=session_spend,
                    note=self._guard_note(tokens, started,
                                          conversation_id))
            # A session at or past the rollover threshold is replaced before
            # the next subprocess run: the user never restarts anything.
            if (rollovers < cfg.max_rollovers
                    and session_tokens + session_spend >= cfg.rollover_tokens):
                session_tokens = 0
                session_spend = 0
                rollovers += 1
                create = True
                pending_session = str(uuid4())
                pending_reason = "rollover"
                prompt = self._rollover_prompt(conversation_id, project, repo,
                                               raw_text, pieces, is_boss=is_boss)
            iterations += 1
            # Every subprocess run gets its own directory: a run that times out
            # (or dies before writing) can never leave an export.json behind
            # for the next run to read as its own.
            run_dir = os.path.join(output_dir, str(iterations))
            state = {"steps": 0}

            def on_step(step, entry=None, _state=state, _base=steps_done):
                _state["steps"] = max(_state["steps"], int(step))
                self.board.advance(conversation_id, _base + int(step),
                                   phase=phase_of(entry))

            # Only the budget the message has left reaches the subprocess, so
            # a multi-chunk message cannot outspend the guard.
            budget = self._budget(tokens, started, conversation_id)
            # The turn's own identity travels with the run: the admin wiring
            # must follow the conversation through a rollover, before the store
            # has been told about the fresh session.
            budget["conversation"] = conversation_id
            budget["boss"] = bool(is_boss)
            try:
                if create:
                    result = runner.create(
                        session_id if pending_session is None else pending_session,
                        repo, prompt, run_dir, on_step=on_step, budget=budget)
                    if pending_session is not None:
                        # The fresh session really answered: now, and only now,
                        # the conversation points at it and the transcript
                        # carries the marker row (a fallback's own plain-words
                        # row is written when the message is stored).
                        self.store.rollover_session(conversation_id, pending_session)
                        if pending_reason == "rollover":
                            self.store.append_message(conversation_id, "system",
                                                      ROLLOVER_MARKER)
                        elif pending_reason == "switch":
                            self.store.append_message(conversation_id, "system",
                                                      SWITCH_MARKER)
                        session_id = pending_session
                        session_ids.append(pending_session)
                        pending_session = None
                        pending_reason = None
                else:
                    result = runner.resume(session_id, repo, prompt, run_dir,
                                           on_step=on_step, budget=budget)
            except ProviderUnavailableError as error:
                # The resolved provider cannot serve this turn at all: keep the
                # same message going on the fallback, from a carried-over
                # summary, and say so in plain words once.
                if fallback_used or self.fallback is None:
                    raise
                fallback_used = True
                active_role = dict(self.fallback)
                runner = self.runner_for(active_role)
                transcript_note = fallback_note("boss", error.provider,
                                                active_role["model"])
                session_tokens = 0
                session_spend = 0
                create = True
                pending_session = str(uuid4())
                pending_reason = "fallback"
                prompt = self._rollover_prompt(conversation_id, project, repo,
                                               raw_text, pieces, is_boss=is_boss)
                continue
            create = False
            # A run that streamed nothing may still have made steps (a
            # non-streaming tool-only chunk): the export counts those.
            iteration_steps = max(state["steps"], int(result.steps or 0))
            result_usage = result.usage or {}
            spent = result_usage.get("total_tokens") or 0
            tokens += int(spent)
            session_spend += int(spent)
            for key in usage:
                value = result_usage.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    usage[key] += int(value)
            if result.reply:
                pieces.append(result.reply)
            progressed = bool(result.reply) or iteration_steps > 0
            steps_done += max(iteration_steps, 1)
            self.board.advance(conversation_id, steps_done)
            if not result.stopped:
                return finish(pieces, usage, tokens, session_ids,
                                    iterations=iterations, rollovers=rollovers,
                                    session_spend=session_spend)
            if result.context_too_long:
                if rollovers < cfg.max_rollovers:
                    # The prompt no longer fits: a fresh session with the
                    # summary carries the same message on, seamlessly.
                    session_tokens = 0
                    session_spend = 0
                    rollovers += 1
                    create = True
                    pending_session = str(uuid4())
                    pending_reason = "rollover"
                    prompt = self._rollover_prompt(conversation_id, project,
                                                   repo, raw_text, pieces,
                                                   is_boss=is_boss)
                    continue
                return finish(
                    pieces, usage, tokens, session_ids, stopped=True,
                    iterations=iterations, rollovers=rollovers,
                    session_spend=session_spend,
                    note=STOPPED_NOTE % {"reason": "the conversation outgrew the "
                                                   "model's context window"})
            trip = self._trip(tokens, started, conversation_id)
            if trip is not None:
                return finish(pieces, usage, tokens, session_ids,
                                    stopped=True, iterations=iterations,
                                    rollovers=rollovers,
                                    session_spend=session_spend, note=trip)
            if result.stop_reason in CHUNK_STOP_REASONS:
                if not progressed:
                    empty_runs += 1
                    if empty_runs >= cfg.empty_continue_cap:
                        return finish(
                            pieces, usage, tokens, session_ids, stopped=True,
                            iterations=iterations, rollovers=rollovers,
                            session_spend=session_spend,
                            note=NO_PROGRESS_NOTE % {"count": empty_runs})
                else:
                    empty_runs = 0
                # Under the guard: continue the same message silently, with no
                # synthetic user row and no limit wording anywhere.
                prompt = CONTINUE_PROMPT
                continue
            if result.stop_reason == "timeout":
                # Our own hard kill. A run that was making progress may be
                # continued; one that produced nothing is not retried.
                if progressed:
                    prompt = CONTINUE_PROMPT
                    continue
                return finish(pieces, usage, tokens, session_ids,
                                    stopped=True, iterations=iterations,
                                    rollovers=rollovers,
                                    session_spend=session_spend,
                                    note=STEP_TIMEOUT_NOTE)
            return finish(
                pieces, usage, tokens, session_ids, stopped=True,
                iterations=iterations, rollovers=rollovers,
                session_spend=session_spend,
                note=STOPPED_NOTE % {"reason": result.stop_reason or "stopped"})

    # -- pieces of the loop -----------------------------------------------

    def _rollover_prompt(self, conversation_id, project, repo, raw_text, pieces,
                         is_boss=False):
        """The one prompt a fresh session receives: preamble + the carried-over
        summary (including the partial pieces of this turn so far) + the raw
        user message. Never a bare ``continue``, never a wrapped prompt."""
        cfg = self.config
        history = list(self.store.read_messages(conversation_id))
        partial = "\n\n".join(piece for piece in pieces if piece)
        if partial:
            history.append({"role": "assistant", "text": partial})
        summary = build_summary(history, cfg.summary_messages, cfg.summary_chars)
        header = self.preamble(project["name"], repo, is_boss=is_boss)
        parts = []
        if header:
            parts.append(header)
        if summary:
            parts.append("Earlier in this conversation (summary carried over):\n"
                         + summary)
        if raw_text:
            parts.append(raw_text)
        return "\n\n".join(parts)

    def _elapsed(self, started, conversation_id=None):
        """Seconds this message has really been running.

        A message waiting on the boss's plain-words y/n card is the human
        thinking, not the agent working: that time is taken back out of the
        clock the guard measures, so a 600 s confirmation can never eat the
        message's budget or make it look like a runaway.
        """
        paused = 0.0
        if conversation_id is not None:
            paused = self.waits.paused(conversation_id)
        return max(0.0, self._clock() - started - paused)

    def _budget(self, tokens, started, conversation_id=None):
        """The budget the next subprocess may still use: what is left of the
        hidden runaway guard in tokens and seconds, and a hard per-run timeout
        that cannot outlive it."""
        cfg = self.config
        elapsed = self._elapsed(started, conversation_id)
        remaining_tokens = max(1, int(cfg.runaway_tokens) - int(tokens))
        remaining_seconds = max(1, int(round(cfg.runaway_seconds - elapsed)))
        timeout = float(remaining_seconds)
        runner_timeout = getattr(self.vibe, "turn_timeout", None)
        if (isinstance(runner_timeout, (int, float))
                and not isinstance(runner_timeout, bool) and runner_timeout > 0):
            timeout = min(timeout, float(runner_timeout))
        budget = {"max_tokens": remaining_tokens, "time_limit": remaining_seconds,
                  "turn_timeout": max(1.0, timeout)}
        if conversation_id is not None:
            # The runner asks this every poll: while a card is pending, the
            # human is thinking and the hard kill must not fire.
            budget["waiting"] = (lambda key=conversation_id:
                                 self.waits.waiting(key))
        return budget

    def _trip(self, tokens, started, conversation_id=None):
        """The plain-English note when the single hidden guard has tripped, or
        None while the message may still continue."""
        if tokens >= self.config.runaway_tokens:
            return self._guard_note(tokens, started, conversation_id)
        if self._elapsed(started, conversation_id) >= self.config.runaway_seconds:
            return self._guard_note(tokens, started, conversation_id)
        return None

    def _guard_note(self, tokens, started, conversation_id=None):
        elapsed = self._elapsed(started, conversation_id)
        minutes = max(1, int(round(elapsed / 60.0)))
        return GUARD_NOTE % {"tokens": "{:,}".format(int(tokens)),
                             "minutes": minutes}

    def _result(self, pieces, usage, tokens, session_ids, stopped=False,
                iterations=1, rollovers=0, note=None, session_spend=0,
                role=None, transcript_note=None, fallback=False):
        reply = "\n\n".join(piece for piece in pieces if piece)
        if note:
            reply = (reply + "\n\n" + note) if reply else note
        return _Progress(reply=reply, stopped=bool(stopped),
                         usage=(dict(usage) if tokens else None), tokens=tokens,
                         session_ids=session_ids, iterations=iterations,
                         rollovers=rollovers, sessions_used=len(session_ids),
                         session_spend=session_spend, role=role,
                         note=transcript_note, fallback=fallback)


class _Progress:
    """The engine's internal result of one message (see TurnRun).

    ``note`` is the one plain-words row the transcript gets before the answer
    (a fallback, never a limit), ``role`` the provider/model that actually
    answered -- the fallback's when the resolved one could not -- and
    ``fallback`` says whether that role is the fallback one.
    """

    def __init__(self, reply, stopped, usage, tokens, session_ids, iterations,
                 rollovers, sessions_used, session_spend=0, role=None, note=None,
                 fallback=False):
        self.reply = reply
        self.stopped = stopped
        self.usage = usage
        self.tokens = tokens
        self.session_ids = session_ids
        self.iterations = iterations
        self.rollovers = rollovers
        self.sessions_used = sessions_used
        # The part of ``tokens`` the session current at the end of the message
        # spent: what its session_tokens counter may take.
        self.session_spend = int(session_spend)
        self.role = role
        self.note = note
        self.fallback = bool(fallback)
