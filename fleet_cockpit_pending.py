"""Pending-action store for the cockpit's prepare/confirm handshake.

A destructive task action (cancel / requeue / note-requeue) is always two
requests: ``POST /v1/tasks/{id}/action`` (prepare) only *records* what would
happen and hands back a random pending id; ``POST /v1/tasks/{id}/confirm`` is
the single request that executes, and only when the presented id matches a
live, unused prepare that is bound to the same ``(kind, id, action, note)``.
``POST /v1/tasks/{id}/abort`` drops a prepare without executing anything.
Machine pause/resume reuses the same store with ``kind="machine"`` and the
runner name as the id, so a task pending and a machine pending can never
collide even when a task id and a runner name are the same string.

The store is pure stdlib, guarded by one ``threading.Lock`` (the cockpit
server is threaded, so no shared mutable state lives outside it), and takes
an injectable ``clock`` so tests can age entries without sleeping. Expiry is
lazy — checked on use — plus pruned on every prepare; there is no background
thread, no timer and no sleep anywhere. Ids are 32 random bytes from
``secrets.token_hex(32)`` and are compared with ``hmac.compare_digest``; a
lookup that matches nothing (or a mismatched kind / id / action / note) never
consumes the entry, so a wrong confirm cannot burn the right one.
"""

import hmac
import re
import secrets
import threading
import time

DEFAULT_TTL = 120.0
DEFAULT_CAP = 64
PENDING_ID_HEX = 64  # secrets.token_hex(32) -> 64 hex chars
KINDS = ("task", "machine")
_HEX64 = re.compile(r"[0-9a-f]{64}")


def is_pending_id(value):
    """True when value looks like a pending id (64 lowercase hex chars)."""
    return isinstance(value, str) and _HEX64.fullmatch(value) is not None


def check_kind(kind):
    """Validate an entry kind; raises ValueError for anything else."""
    if kind not in KINDS:
        raise ValueError("kind must be one of %r, got %r" % (KINDS, kind))
    return kind


class PendingStore:
    """Thread-safe store of live pending actions.

    One live entry per ``(kind, id, action)`` where ``kind`` is ``"task"``
    (the id is a task id) or ``"machine"`` (the id is a runner name): a new
    prepare replaces the old one *of the same kind only*. At most ``cap``
    live entries; when a prepare would exceed the cap the oldest entry is
    evicted, so a leaking client cannot grow the store. Entries expire
    ``ttl`` seconds after they were prepared (lazy check on use, prune on
    prepare).
    """

    def __init__(self, ttl=DEFAULT_TTL, cap=DEFAULT_CAP, clock=None):
        self._ttl = float(ttl)
        if not self._ttl > 0:
            raise ValueError("ttl must be positive")
        self._cap = int(cap)
        if self._cap < 1:
            raise ValueError("cap must be at least 1")
        self._clock = clock if clock is not None else time.monotonic
        self._lock = threading.Lock()
        # pending_id -> {"kind", "task_id", "action", "note", "expires_at"};
        # dict order is insertion order, so the oldest entry is first. The id
        # field is called "task_id" for both kinds (for a machine entry it
        # holds the runner name).
        self._entries = {}
        self._by_key = {}  # (kind, task_id, action) -> pending_id

    def _now(self):
        return float(self._clock())

    def _key(self, entry):
        return (entry["kind"], entry["task_id"], entry["action"])

    def _prune(self, now):
        """Drop expired entries and evict the oldest past the cap.

        The caller must hold the lock.
        """
        for pending_id in [
            pid for pid, entry in self._entries.items() if entry["expires_at"] <= now
        ]:
            entry = self._entries.pop(pending_id)
            key = self._key(entry)
            if self._by_key.get(key) == pending_id:
                del self._by_key[key]
        while len(self._entries) > self._cap:
            oldest = next(iter(self._entries))
            entry = self._entries.pop(oldest)
            key = self._key(entry)
            if self._by_key.get(key) == oldest:
                del self._by_key[key]

    def _lookup(self, pending):
        """Find the entry whose id matches, comparing with compare_digest.

        The caller must hold the lock. Scans at most ``cap`` ids.
        """
        if not is_pending_id(pending):
            return None
        for pending_id in list(self._entries):
            if hmac.compare_digest(pending_id.encode("ascii"),
                                   pending.encode("ascii")):
                return pending_id
        return None

    def _drop(self, pending_id):
        """Remove one entry and its key index. The caller must hold the lock."""
        entry = self._entries.pop(pending_id, None)
        if entry is None:
            return None
        key = self._key(entry)
        if self._by_key.get(key) == pending_id:
            del self._by_key[key]
        return entry

    def prepare(self, task_id, action, note=None, *, kind="task"):
        """Record a pending action and return ``(pending_id, expires_in)``.

        ``kind`` is ``"task"`` or ``"machine"`` and tags the entry: the same
        ``(id, action)`` prepared under the two kinds are two independent
        entries, and only a take/abort of the same kind can touch one.
        Replaces any live pending for the same ``(kind, id, action)``; prunes
        expired entries first and evicts the oldest entry when over the cap.
        Never touches anything outside this store.
        """
        check_kind(kind)
        with self._lock:
            now = self._now()
            self._prune(now)
            key = (kind, task_id, action)
            old = self._by_key.get(key)
            if old is not None:
                self._drop(old)
            pending_id = secrets.token_hex(32)
            expires_at = now + self._ttl
            self._entries[pending_id] = {
                "kind": kind,
                "task_id": task_id,
                "action": action,
                "note": note,
                "expires_at": expires_at,
            }
            self._by_key[key] = pending_id
            self._prune(now)
            return pending_id, max(0, int(round(expires_at - now)))

    def take(self, pending, task_id, action=None, note=None, *, kind="task"):
        """Single-use confirm: return the entry dict, or None.

        None means "unknown, expired, used or mismatched" — the caller answers
        409 and makes no other call. A mismatched kind / task id / action /
        note does NOT consume the entry, so the right pair still works
        afterwards. A pending prepared as one kind is never returned for a
        take of the other kind.
        """
        with self._lock:
            now = self._now()
            self._prune(now)
            pending_id = self._lookup(pending)
            if pending_id is None:
                return None
            entry = self._entries[pending_id]
            if entry["kind"] != kind or entry["task_id"] != task_id:
                return None
            if action is not None and entry["action"] != action:
                return None
            if note is not None and entry["note"] != note:
                return None
            return dict(self._drop(pending_id))

    def abort(self, pending, task_id, *, kind="task"):
        """Drop a live pending action; True when one was removed.

        Unknown/expired/used ids and a mismatched kind or task id return
        False and change nothing.
        """
        with self._lock:
            now = self._now()
            self._prune(now)
            pending_id = self._lookup(pending)
            if pending_id is None:
                return False
            entry = self._entries[pending_id]
            if entry["kind"] != kind or entry["task_id"] != task_id:
                return False
            self._drop(pending_id)
            return True

    def __len__(self):
        with self._lock:
            return len(self._entries)
