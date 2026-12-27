"""The boss conversation's guarded admin actions (``fleet_cockpit_admin``).

Everything here runs without a server and without touching a real host: the
executor's command runner, its detached spawn and the queue-facing ops are
injected fakes, so the tests assert the argv that would run, the order it would
run in, and -- above all -- that a hard safety rule is refused in code before
anything is prepared.

Two things are executed for real: the apply path, against a temp git repository
built in the test, and the installed ``fleet-admin`` helper, against a loopback
stub of the cockpit's own two admin routes.
"""

import ast
import atexit
import base64
import contextlib
import hashlib
import io
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import cockpit_server
import fleet_cockpit_admin as admin
import fleet_cockpit_chat
import redact
from fleet_cockpit_vibe import ConfirmWaits

SHA = "c7dfa73315f2b3871ef9e39362a4c333a451e2ec"
TREE = "4e6f742d612d7265616c2d747265652d6964"

#: Fixtures shaped like secrets, assembled from pieces so this file itself
#: never carries a pattern a secret scan would flag: only the assertions need
#: the finished shape.
FAKE_OPENAI_KEY = "sk" + "-" + "abcdefghijklmnopqrstuvwx"
FAKE_AWS_KEY_ID = "AKIA" + "ABCDEFGHIJKLMNOP"
FAKE_GITHUB_TOKEN = "ghp" + "_" + "abcdefghijklmnopqrstu"


def _b64url(claims):
    """One JWT segment, encoded the way a real token carries it."""
    raw = json.dumps(claims, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


#: An RS256 token's header names its signing key, so its first segment is far
#: longer than a bare HS256 one -- long enough that a header cap sized for the
#: short form stops matching inside the token and lets the whole token through.
LONG_HEADER_JWT = ".".join((
    _b64url({"alg": "RS256", "typ": "JWT",
             "kid": "2026-07-key-rotation-4f2b9c1e"}),
    _b64url({"iss": "https://auth.fleet.example", "sub": "admin-7f2c",
             "exp": 1893456000, "scope": "cockpit:apply"}),
    "sT9Yq2LmXp7Rk4VnJ8Wc3Bd6Fg1Hj5Kc0Lp2Qr8SvuE4Wm7Za1Bc3De5Fg7Hi9Jk",
))

#: A token body of the shortest length the scan has always refused. A raised
#: floor here would be a key format the diff scan stops refusing.
SHORT_OPENAI_KEY = "sk-" + "A1b2C3d4E5f6G7h8"

#: Secret shapes ``redact`` recognizes, each assembled from pieces: the diff
#: scan must count every one of them, and only count it in an added line. The
#: long-header JWT and the short token bodies pin coverage the scan already had.
DIFF_SECRETS = (
    ("anthropic", "sk-ant-" + "api03-" + "Zz9Yy8Xx7Ww6Vv5Uu4Tt" * 2),
    ("openai-project", "sk-proj-" + "A1b2C3d4E5f6G7h8I9j0" * 2),
    ("openai-short", SHORT_OPENAI_KEY),
    ("google-api", "AIza" + "SyD-abcdefghijklmnopqrstuvwxyz12345"),
    ("github-refresh", "ghr_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"),
    ("github-oauth", "gho_" + "q" * 36),
    ("github-short", FAKE_GITHUB_TOKEN),
    ("github-pat", "github_pat_" + "11ABCDEFG0" + "x" * 40),
    ("aws", "AKIA" + "IOSFODNN7EXAMPLE"),
    ("slack", "xox" + "b-123456789012-1234567890123-"
              + "AbCdEfGhIjKlMnOpQrStUvWx"),
    ("jwt", "eyJhbGciOiJIUzI1NiJ9" + ".eyJzdWIiOiIxMjM0NTY3ODkwIn0"
            + ".dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"),
    ("jwt-rs256-kid", LONG_HEADER_JWT),
)

#: A private key's header alone: the scan refuses a key that is still being
#: pasted, while ``redact`` needs the whole block to mask it.
PEM_HEADER = "-----BEGIN " + "RSA PRIVATE KEY-----"

#: Added lines of ordinary code: an identifier that merely starts like a
#: prefix, a task slug, a commit sha, a value read from the environment.
DIFF_BENIGN = (
    "+import sklearn  # scikit-learn naming, not a key",
    "+slug = 'task-2026-12-07-secrets-audit'",
    "+risk = 'risk-assessment-for-the-quarterly-planning-cycle'",
    "+sha = '3f786850e387550fdab836ed7e6dc881de23001b'",
    "+note = 'AKIA is a prefix but AKIA123 is too short'",
    "+short = 'ghp_short'",
    "+token = os.environ.get('FLEET_TOKEN', '')",
    "+api_key = settings.api_key",
    "+password = getpass.getpass('pass: ')",
    "+    self.assertEqual(scan_diff(diff), (0, []))",
)
FLEET_HOME = os.path.join(os.sep, "home", "fleet")


@contextlib.contextmanager
def fake_env(**values):
    """Set environment variables for one block, then put them back."""
    saved = {key: os.environ.get(key) for key in values}
    for key, value in values.items():
        os.environ[key] = str(value)
    try:
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def script_constants():
    """The installed helper's module-level numbers, read from its own source."""
    found = {}
    for node in ast.parse(admin.FLEET_ADMIN_SCRIPT).body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if not isinstance(target, ast.Name):
            continue
        try:
            found[target.id] = ast.literal_eval(node.value)
        except ValueError:
            continue
    return found


def deferred_payload(script):
    """The payload a generated helper decodes, read back from its own source."""
    for node in ast.parse(script).body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and getattr(node.targets[0], "id", "") == "PAYLOAD"):
            return json.loads(ast.literal_eval(node.value.args[0]))
    raise AssertionError("the deferred helper assigns no PAYLOAD")


def helper_module():
    """The helper's source, exec'd as a module a test can drive in-process."""
    namespace = {"__name__": "fleet_admin_helper"}
    exec(compile(admin.FLEET_ADMIN_SCRIPT, "fleet-admin", "exec"), namespace)
    return namespace


def closed_port():
    """A loopback port nothing listens on: bind one, note it, close it."""
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


class FakeRunner:
    """Records every argv; answers from a scripted list, then a default."""

    def __init__(self, results=None, default=None):
        self.calls = []
        self.results = list(results or [])
        self.default = default or admin.CommandResult(0, "ok")

    def __call__(self, argv, timeout=None):
        self.calls.append(list(argv))
        # A short sha is resolved to its whole commit id the way git answers,
        # so a test may activate with the seven characters an operator types.
        if "rev-parse" in argv:
            lines = []
            for arg in argv:
                if str(arg).endswith("^{commit}"):
                    lines.append(SHA)
                elif str(arg).endswith("^{tree}"):
                    lines.append(TREE)
            if lines:
                return admin.CommandResult(0, "\n".join(lines) + "\n")
        if self.results:
            return self.results.pop(0)
        return self.default

    def argv(self):
        return [" ".join(call) for call in self.calls]


class PushFake:
    """Answers the push's argv by shape, and leaves the bundle git would write.

    A push has no fixed number of commands -- a fetch, a base that may need
    resolving, one ``show`` per commit -- so this fake answers each command it
    recognises instead of counting calls. ``overrides`` maps a marker that
    appears in an argv to the result that step answers with, so a test can
    break exactly one step, and ``bundles``/``uploaded``/``mode``/``staging``
    record what the real commands left behind.
    """

    def __init__(self, head=SHA, tree=TREE, base="d" * 40, synced_head=None,
                 synced_tree=None, scan_head="0 hits\n", scan_base="0 hits\n",
                 body="chore: one\n\n" + admin.SIGN_OFF,
                 name=admin.COMMIT_NAME, email=admin.COMMIT_EMAIL,
                 diff="--- a/x\n+++ b/x\n+y = 1\n", bundle_head=None,
                 overrides=None):
        self.head = head
        self.tree = tree
        self.base = base
        self.synced_head = synced_head or head
        self.synced_tree = synced_tree or tree
        self.scan_head = scan_head
        self.scan_base = scan_base
        self.body = body
        self.name = name
        self.email = email
        self.diff = diff
        self.bundle_head = bundle_head or head
        self.overrides = dict(overrides or {})
        self.calls = []
        self.bundles = []
        self.uploaded = None
        self.mode = None
        self.staging = None

    def argv(self):
        return [" ".join(call) for call in self.calls]

    def __call__(self, argv, timeout=None):
        self.calls.append(list(argv))
        line = " ".join(argv)
        for marker, result in self.overrides.items():
            if marker in line:
                return result
        if argv[0] == "bash":                       # privacy_scan.sh
            return admin.CommandResult(
                0, self.scan_head if argv[-1] == "HEAD" else self.scan_base)
        if argv[0] == "scp":
            self.uploaded = argv[-2]
            self.mode = os.stat(argv[-2]).st_mode & 0o777
            self.staging = argv[-1].split(":", 1)[-1]
            return admin.CommandResult(0, "")
        if argv[0] == "ssh":
            if "rev-parse 'HEAD^{tree}'" in argv[2]:
                return admin.CommandResult(
                    0, "%s\n%s\n" % (self.synced_head, self.synced_tree))
            return admin.CommandResult(0, "")
        if "bundle" in argv and "create" in argv:
            path = argv[argv.index("create") + 1]
            with open(path, "wb") as handle:
                handle.write(b"# v2 git bundle\n")
            self.bundles.append(path)
            return admin.CommandResult(0, "")
        if "bundle" in argv and "list-heads" in argv:
            return admin.CommandResult(0, "%s HEAD\n" % self.bundle_head)
        if "remote" in argv:
            return admin.CommandResult(0, "origin\n")
        if "fetch" in argv:
            return admin.CommandResult(0, "")
        if "rev-list" in argv:
            return admin.CommandResult(0, self.head + "\n")
        if "show" in argv:
            return admin.CommandResult(
                0, "%s\x00%s\x00%s\x00%s\x00%s"
                % (self.name, self.email, self.name, self.email, self.body))
        if "diff" in argv:
            return admin.CommandResult(0, self.diff)
        if any(arg.endswith("^{tree}") for arg in argv):
            return admin.CommandResult(0, self.tree + "\n")
        if any("origin/main" in arg for arg in argv):
            return admin.CommandResult(0, self.base + "\n")
        return admin.CommandResult(0, self.head + "\n")


class TimedRunner(FakeRunner):
    """A recorder that also keeps the timeout every argv was given."""

    def __init__(self, results=None, default=None):
        super().__init__(results=results, default=default)
        self.timeouts = []

    def __call__(self, argv, timeout=None):
        self.timeouts.append(timeout)
        return super().__call__(argv, timeout)


class FakeTests:
    """The affected-test hook: records the tests a rebased push reruns."""

    def __init__(self, ok=True, text="3 passed in 0.11s"):
        self.calls = []
        self.ok = ok
        self.text = text

    def __call__(self, repo, tests, timeout=None):
        self.calls.append((repo, list(tests)))
        if self.ok:
            return admin.CommandResult(0, self.text)
        return admin.CommandResult(1, "1 failed, 2 passed",
                                   "FAILED test_fleet_tui.py::t - AssertionError")


class RebaseFake(PushFake):
    """A push whose ``origin/main`` has moved ahead of the local commits.

    Every answer :class:`PushFake` gives still holds; on top of them this fake
    makes ``origin/main`` diverged, the tree clean (unless ``dirty``), the
    rebase either apply or conflict, and the replayed files known. It records
    the rebase itself and every ``git rebase --abort``.
    """

    def __init__(self, rebased=None, merged=None, files=("fleet_tui.py",),
                 conflict=False, conflicted=("notes.txt",), dirty=False,
                 **kwargs):
        self.rebased = rebased or ("a" * 40)
        kwargs.setdefault("head", self.rebased)
        super().__init__(**kwargs)
        self.merged = merged or ("b" * 40)
        self.files = list(files)
        self.conflict = conflict
        self.conflicted = list(conflicted)
        self.dirty = dirty
        self.rebases = []
        self.aborts = []
        self.resets = []
        self.rebased_now = False

    def __call__(self, argv, timeout=None):
        if "rebase" in argv:
            self.calls.append(list(argv))
            if "--abort" in argv:
                self.aborts.append(" ".join(argv))
                return admin.CommandResult(0, "")
            self.rebases.append(" ".join(argv))
            if self.conflict:
                return admin.CommandResult(
                    1, "", "CONFLICT (content): Merge conflict in notes.txt")
            self.rebased_now = True
            return admin.CommandResult(0, "Successfully rebased and updated.")
        if "reset" in argv:
            self.calls.append(list(argv))
            self.resets.append(" ".join(argv))
            if "--keep" in argv and self.HEAD_BEFORE in argv:
                self.rebased_now = False
            return admin.CommandResult(0, "")
        if "status" in argv and "--porcelain" in argv:
            self.calls.append(list(argv))
            return admin.CommandResult(0, " M notes.txt\n" if self.dirty else "")
        if "--diff-filter=U" in argv:
            self.calls.append(list(argv))
            return admin.CommandResult(
                0, "".join(path + "\n" for path in self.conflicted))
        if "--name-only" in argv:
            self.calls.append(list(argv))
            return admin.CommandResult(0, "".join(path + "\n" for path in self.files))
        if "merge-base" in argv and "--is-ancestor" in argv:
            self.calls.append(list(argv))
            # After a rebase onto origin/main, origin/main IS an ancestor of
            # HEAD; putting HEAD back on HEAD_BEFORE makes it diverged again.
            return admin.CommandResult(0 if self.rebased_now else 1, "")
        if "merge-base" in argv:
            self.calls.append(list(argv))
            return admin.CommandResult(0, self.merged + "\n")
        if "rev-parse" in argv and argv[-1] == "HEAD":
            self.calls.append(list(argv))
            return admin.CommandResult(0, (self.rebased if self.rebased_now
                                           else self.HEAD_BEFORE) + "\n")
        return PushFake.__call__(self, argv, timeout)

    #: The commit this checkout had before the rebase replayed it.
    HEAD_BEFORE = SHA


class FakeSpawn:
    """Records the detached helper instead of starting one."""

    def __init__(self):
        self.scripts = []
        self.names = []

    def __call__(self, script, name):
        self.scripts.append(script)
        self.names.append(name)
        return admin.CommandResult(0, "detached %s" % name)

    def text(self):
        return "\n".join(self.scripts)


class FakeOps(admin.AdminOps):
    """A queue stand-in: known runners, tasks, pause/resume/preflight."""

    def __init__(self, runners=None, tasks=None, exports=None):
        self.calls = []
        self._runners = runners if runners is not None else [
            {"runner": "vivobook", "online": True, "paused": False,
             "health": {"ok": True}, "roles": ["work", "review"],
             "providers": ["vibe"], "arch": "amd64", "task_id": None},
            {"runner": "worker1", "online": True, "paused": False,
             "health": {"ok": True}, "roles": ["work"], "providers": ["claude"],
             "arch": "arm64", "task_id": None},
        ]
        self._tasks = dict(tasks or {})
        self._exports = dict(exports or {})

    def status(self):
        self.calls.append(("status",))
        return "2 machine(s): 2 online, 0 paused; 0 live turn(s) here"

    def runners(self):
        self.calls.append(("runners",))
        return "\n".join("%s online health=ok task=idle"
                         % runner["runner"] for runner in self._runners)

    def machines(self):
        self.calls.append(("machines",))
        return "vivobook amd64 online provider=vibe health=ok paused=no"

    def logs(self, task_id):
        self.calls.append(("logs", task_id))
        return "log for %s" % task_id

    def task(self, task_id):
        self.calls.append(("task", task_id))
        if task_id not in self._tasks:
            raise admin.AdminError(404, "unknown task")
        return dict(self._tasks[task_id])

    def export(self, task_id):
        self.calls.append(("export", task_id))
        if task_id not in self._exports:
            raise admin.AdminError(409, "task %s is not ready" % task_id)
        return dict(self._exports[task_id])

    def pause(self, runner):
        self.calls.append(("pause", runner))

    def resume(self, runner):
        self.calls.append(("resume", runner))

    def preflight(self):
        self.calls.append(("preflight",))
        return True

    def mark_applied(self, task_id):
        self.calls.append(("mark_applied", task_id))


def temp_home():
    """A throwaway home for one executor, removed when the run ends.

    An activation records itself in its own home (``.fleet-admin/activation``
    ``.json``), so every executor gets a private one: no test writes into the
    real home, and one test's activation never refuses the next test's.
    """
    path = tempfile.mkdtemp(prefix="fleet-admin-home-")
    atexit.register(shutil.rmtree, path, True)
    return path


def executor(ops=None, run=None, spawn=None, **kwargs):
    kwargs.setdefault("home", temp_home())
    kwargs.setdefault("repo_root", "/repos")
    return admin.AdminExecutor(ops=ops if ops is not None else FakeOps(),
                               run=run if run is not None else FakeRunner(),
                               spawn=spawn if spawn is not None else FakeSpawn(),
                               **kwargs)


def git(argv, cwd):
    """Run one git argv in a temp repo; the tests own that directory."""
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["HOME"] = cwd
    proc = subprocess.run(["git"] + list(argv), cwd=cwd, capture_output=True,
                          text=True, env=env, timeout=120)
    if proc.returncode != 0:
        raise AssertionError("git %s failed: %s" % (" ".join(argv), proc.stderr))
    return proc.stdout


class ReadyTask:
    """A ready task with a real patch, built in a real temp git repository."""

    def __init__(self, test, content="one\n", change="one\ntwo\n"):
        self.root = tempfile.mkdtemp(prefix="admin-apply-")
        test.addCleanup(shutil.rmtree, self.root, True)
        self.repo = os.path.join(self.root, admin.PUSH_REPO)
        os.makedirs(self.repo)
        git(["init", "-q", "-b", "main"], self.repo)
        self.path = os.path.join(self.repo, "notes.txt")
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write(content)
        git(["add", "notes.txt"], self.repo)
        git(["-c", "user.name=" + admin.COMMIT_NAME,
             "-c", "user.email=" + admin.COMMIT_EMAIL,
             "commit", "-q", "-s", "-m", "chore: seed"], self.repo)
        self.base = git(["rev-parse", "HEAD"], self.repo).strip()
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write(change)
        self.patch = git(["diff"], self.repo).encode("utf-8")
        git(["checkout", "--", "notes.txt"], self.repo)

    def ops(self, status="ready", patch=None, digest=None):
        patch = self.patch if patch is None else patch
        task = {"id": "t-ready", "status": status, "base_sha": self.base}
        exported = {"patch": patch,
                    "digest": (hashlib.sha256(patch).hexdigest()
                               if digest is None else digest),
                    "base_sha": self.base}
        return FakeOps(tasks={"t-ready": task}, exports={"t-ready": exported})

    def head(self):
        return git(["rev-parse", "HEAD"], self.repo).strip()

    def log(self, fmt):
        return git(["log", "-1", "--format=" + fmt], self.repo).strip()


class TestHardRules(unittest.TestCase):
    """The rules that no prompt and no confirmation can talk past."""

    def refuse(self, action, detail):
        with self.assertRaises(admin.AdminDenied) as caught:
            admin.check_action(action, detail)
        self.assertEqual(caught.exception.status, 403)
        return caught.exception.message

    def remote(self, command, **extra):
        detail = {"host": "oracle-worker-1", "command": command}
        detail.update(extra)
        return admin.check_action("remote", detail)

    def refused_remote(self, command, **extra):
        with self.assertRaises(admin.AdminDenied):
            self.remote(command, **extra)

    def test_myprod_is_refused_everywhere(self):
        self.assertIn("Myprod", self.refuse("remote", {
            "host": "oracle-worker-1", "command": "ls ~/Myprod"}))
        self.assertIn("Myprod", self.refuse("apply", {"repo": "myprod"}))
        self.assertIn("Myprod", self.refuse("remote", {
            "host": "oracle-worker-1", "command": "git -C /home/x/Myprod status"}))

    def test_only_agent_orchestrator_is_pushed(self):
        for name in ("bpfilter", "hami", "some-other-repo"):
            with self.assertRaises(admin.AdminDenied):
                admin.check_action("push", {"repo": name})
        self.assertEqual(admin.check_action("push", {"repo": "agent-orchestrator"}),
                         ("risky", {"repo": "agent-orchestrator"}))

    def test_a_multi_repo_project_never_widens_the_push_rules(self):
        """Every repository of a project is still not pushable: the rules allow
        agent-orchestrator and nothing else, whatever a project holds."""
        for name in ("p4lang", "p4lang-p4c", "p4lang-behavioral-model", "bpfilter"):
            with self.assertRaises(admin.AdminDenied):
                admin.check_action("push", {"repo": name})
            with self.assertRaises(admin.AdminDenied):
                self.remote("git -C ~/%s push origin main" % name)
        self.assertEqual(admin.check_action("push", {"repo": "agent-orchestrator"}),
                         ("risky", {"repo": "agent-orchestrator"}))
        # the force flags stay refused for a project repository too
        for command in ("git -C ~/p4lang-p4c push --force origin main",
                        "git -C ~/p4lang-p4c push -f origin main"):
            self.refused_remote(command)

    def test_force_push_and_history_rewrites_are_refused(self):
        for command in ("git push --force origin main",
                        "git push -f origin main",
                        "git push origin main --force-with-lease",
                        "git reset --hard origin/main",
                        "git filter-branch --all"):
            with self.assertRaises(admin.AdminDenied):
                self.remote(command)

    def test_a_git_flag_before_the_verb_does_not_hide_a_force_push(self):
        for command in ("git -C ~/bpfilter push -f origin main",
                        "git -C /home/x/agent-orchestrator reset --hard",
                        "git --git-dir=/home/x/r/.git push --force origin main",
                        "git -c core.pager=cat push -uf origin main",
                        "git push origin +HEAD:main",
                        "git push origin +main",
                        "git push git@github.com:me/hami main",
                        "git push --mirror origin"):
            with self.assertRaises(admin.AdminDenied):
                self.remote(command)
        # A plain push is refused too: the guarded push action runs the scan.
        message = self.refuse("remote", {"host": "oracle-worker-1",
                                         "command": "git push origin main"})
        self.assertIn("privacy scan", message)

    def test_oracle_main_and_worker_one_each_have_one_login(self):
        for command in ("ssh ubuntu@oracle-main-fleet ls",
                        "ssh root@oracle-main-fleet ls",
                        "ssh root@oracle-worker-1 ls",
                        "ssh -l ubuntu oracle-main-fleet ls",
                        "ssh -l root oracle-worker-1 ls",
                        "ssh fleet@oracle-worker-1 ls"):
            self.refused_remote(command)
        with self.assertRaises(admin.AdminDenied):
            admin.check_action("remote", {"host": "oracle-main-fleet",
                                         "user": "ubuntu", "command": "ls"})
        # root is refused as the *detail* user on any host, worker-1 included.
        with self.assertRaises(admin.AdminDenied):
            admin.check_action("remote", {"host": "oracle-worker-1",
                                         "user": "root", "command": "ls"})
        self.assertEqual(self.remote("ls"), ("risky",
                                             {"host": "oracle-worker-1",
                                              "command": "ls"}))
        self.assertEqual(admin.check_action("remote", {
            "host": "oracle-main-fleet", "command": "ls"}),
            ("risky", {"host": "oracle-main-fleet", "command": "ls"}))
        self.remote("ssh ubuntu@oracle-worker-1 uptime")

    def test_sudo_in_any_spelling_is_refused(self):
        for command in ("sudo systemctl restart fleet-queue",
                        "/usr/bin/sudo -n true",
                        "env sudo -E true",
                        "su root -c id",
                        "/bin/su - root",
                        "doas pkg upgrade"):
            self.refused_remote(command)

    def test_the_privileged_gpu_allow_is_only_the_humans_own_command(self):
        """``fleet gpu allow`` starts one privileged container job on the
        operator's laptop, and only ever because a human typed it there: no
        admin action runs it, whatever spelling the command line uses."""
        for command in ("fleet gpu allow --ssh me@laptop CODE",
                        "bin/fleet gpu allow --ssh me@laptop CODE",
                        "cd ~/fleet-run && bin/fleet gpu allow --ssh me@laptop CODE",
                        "python3 fleet_gpu.py allow --ssh me@laptop CODE",
                        "python3 -m fleet_gpu allow --ssh me@laptop CODE",
                        "sh -c 'bin/fleet gpu allow --ssh me@laptop CODE'",
                        "ssh me@laptop 'fleet gpu allow CODE'"):
            message = self.refuse("remote", {"host": "oracle-worker-1",
                                             "command": command})
            self.assertEqual(message, "refused: privileged GPU jobs are only "
                                     "ever allowed by the human on their own "
                                     "machine")
        # The GPU runner's other verbs are not the privileged one.
        self.remote("bin/fleet gpu status")
        self.remote("bin/fleet gpu plug")

    def test_a_recursive_delete_is_checked_on_every_target(self):
        for command in ("rm -rf /",
                        "rm -fr ~/fleet-run",
                        "rm -rf /tmp/x /",
                        "rm -rf /tmp/x/../../home",
                        "rm -rf /tmp/x/../../etc",
                        "rm -rf /tmp/x ~/Documents",
                        "rm -rf /mnt/backup",
                        "rm -rf -- /home",
                        "rm -rf /tmp/x && rm -rf /home"):
            self.refused_remote(command)

    def test_a_plain_delete_is_not_a_recursive_one(self):
        # ``rm -f <file>`` is not a recursive delete: the path rules still
        # apply, but the temp-or-worktree rule does not.
        self.remote("rm -f /tmp/fleet-log.txt")
        self.remote("rm -f ~/fleet-run/nohup.out")

    def test_worktree_and_temp_cleanup_is_allowed(self):
        for command in ("rm -rf /tmp/gate-1234",
                        "rm -rf /tmp/x/build",
                        "rm -rf ~/neon-boss/scratch/gate-r2-part1/build"):
            self.remote(command)

    def test_the_secrets_and_the_system_are_never_named(self):
        for command in ("cat ~/.ssh/id_ed25519",
                        "cat .ssh/id_ed25519",
                        "cat %s/.ssh/config" % FLEET_HOME,
                        "sed -i x /etc/hosts",
                        "cp x /boot/vmlinuz",
                        "ls /mnt/backup"):
            self.refused_remote(command)

    def test_dot_config_is_refused_except_the_fleet_tools_own_folders(self):
        for command in ("cat ~/.config/gh/hosts.yml",
                        "cat %s/.config/gh/hosts.yml" % FLEET_HOME,
                        "cat ~/.config/fleet/../gh/hosts.yml",
                        "cat ~/.config/vibe/../gh/hosts.yml",
                        "cat ~/.config/vibe/../../../.ssh/id_ed25519",
                        "ls %s/.config" % FLEET_HOME):
            self.refused_remote(command)
        for command in ("ls ~/.config/fleet-client",
                        "ls ~/.config/fleet",
                        "cat ~/.config/vibe/config.toml"):
            self.remote(command)

    def test_ai_attribution_is_refused(self):
        for message in ("feat: x\n\nGenerated with Claude Code",
                        "fix: y\n\nCo-Authored-By: Claude <noreply@anthropic.com>",
                        "docs: z (copilot)"):
            with self.assertRaises(admin.AdminDenied):
                admin.check_action("apply", {"task": "t-1", "message": message})

    def test_unknown_actions_and_detail_keys_are_refused(self):
        with self.assertRaises(admin.AdminError) as caught:
            admin.check_action("deploy_everything", {})
        self.assertEqual(caught.exception.status, 400)
        with self.assertRaises(admin.AdminError):
            admin.check_action("status", {"sneaky": "x"})
        with self.assertRaises(admin.AdminError) as caught:
            admin.check_action("push", {"host": "nowhere"})
        self.assertEqual(caught.exception.status, 400)

    def test_restart_is_limited_to_the_three_fleet_services_on_vivobook(self):
        with self.assertRaises(admin.AdminError):
            admin.check_action("restart", {"service": "sshd"})
        with self.assertRaises(admin.AdminDenied):
            admin.check_action("restart", {"service": "fleet-queue",
                                           "host": "oracle-worker-1"})
        self.assertEqual(admin.check_action("restart", {"service": "fleet-cockpit"}),
                         ("risky", {"service": "fleet-cockpit"}))

    def test_restart_follows_the_host_the_cockpit_runs_on(self):
        """The fleet services live on the cockpit's own host, whatever it is."""
        self.assertEqual(admin.check_action("restart", {"service": "fleet-queue"},
                                            local_host="oracle-worker-1"),
                         ("risky", {"service": "fleet-queue"}))
        with self.assertRaises(admin.AdminDenied) as caught:
            admin.check_action("restart", {"service": "fleet-queue",
                                           "host": "vivobook"},
                               local_host="oracle-worker-1")
        self.assertIn("oracle-worker-1", caught.exception.message)
        # ... and the default cockpit still refuses worker-1's services
        with self.assertRaises(admin.AdminDenied):
            admin.check_action("restart", {"service": "fleet-queue",
                                           "host": "oracle-worker-1"})

    def test_vivobook_is_a_remote_host(self):
        self.assertEqual(admin.check_action("remote", {"host": "vivobook",
                                                       "command": "uptime"}),
                         ("risky", {"host": "vivobook", "command": "uptime"}))
        with self.assertRaises(admin.AdminDenied):
            admin.check_action("remote", {"host": "vivobook", "command": "sudo ls"})

    def test_only_the_two_cockpit_hosts_are_known(self):
        with self.assertRaises(admin.AdminError) as caught:
            admin.check_action("status", {}, local_host="oracle-main-fleet")
        self.assertEqual(caught.exception.status, 400)
        with self.assertRaises(admin.AdminError):
            admin.AdminExecutor(local_host="nowhere")

    def test_a_followup_is_capped_and_never_needed(self):
        self.assertEqual(admin.check_action("activate", {"sha": SHA,
                                                         "followup": "run it"}),
                         ("risky", {"sha": SHA, "followup": "run it"}))
        with self.assertRaises(admin.AdminError) as caught:
            admin.check_action("activate", {
                "sha": SHA,
                "followup": "x" * (admin.ACTIVATION_FOLLOWUP_CHARS + 1)})
        self.assertEqual(caught.exception.status, 400)
        self.assertIn("follow-up", caught.exception.message)
        # a follow-up the scan would refuse is refused before any card
        with self.assertRaises(admin.AdminError):
            admin.check_action("activate", {"sha": SHA, "followup": "sudo reboot"})

    def test_apply_needs_a_ready_task_id(self):
        with self.assertRaises(admin.AdminError) as caught:
            admin.check_action("apply", {})
        self.assertEqual(caught.exception.status, 400)
        with self.assertRaises(admin.AdminError):
            admin.check_action("apply", {"sha": SHA})  # a bare sha is unreviewed
        with self.assertRaises(admin.AdminError):
            admin.check_action("apply", {"task": "bad id/with/slashes"})
        self.assertEqual(admin.check_action("apply", {"task": "t-1"}),
                         ("risky", {"task": "t-1"}))

    def test_activate_needs_a_sha(self):
        with self.assertRaises(admin.AdminError):
            admin.check_action("activate", {})
        self.assertEqual(admin.check_action("activate", {"sha": SHA}),
                         ("risky", {"sha": SHA}))

    def test_activate_takes_a_short_sha_and_canonicalises_both_forms(self):
        # Accept short 7+ and the whole forty; compare them as one commit.
        self.assertEqual(admin.check_action("activate", {"sha": SHA[:7]}),
                         ("risky", {"sha": SHA[:7]}))
        with self.assertRaises(admin.AdminError):
            admin.check_action("activate", {"sha": SHA[:6]})
        self.assertEqual(admin.short_sha(SHA), SHA[:7])
        self.assertEqual(admin.short_sha(SHA[:7]), SHA[:7])
        self.assertTrue(admin.same_sha(SHA, SHA[:7]))
        self.assertTrue(admin.same_sha(SHA[:7].upper(), SHA))
        self.assertFalse(admin.same_sha(SHA, "0" * 7))
        self.assertFalse(admin.same_sha("", SHA))

    def test_a_safe_logs_may_name_only_the_three_services(self):
        self.assertEqual(admin.check_action("logs", {"service": "fleet-queue"}),
                         ("safe", {"service": "fleet-queue"}))
        with self.assertRaises(admin.AdminError):
            admin.check_action("logs", {"service": "sshd"})


class TestRepoRoot(unittest.TestCase):
    """``--admin-repo-root`` resolves to one checkout, never a doubled path."""

    def test_the_default_cli_value_is_one_checkout(self):
        default = cockpit_server.DEFAULT_ADMIN_REPO_ROOT
        worker = admin.AdminExecutor(repo_root=default)
        home = os.path.expanduser("~")
        self.assertEqual(worker.repo_path(""),
                         os.path.join(home, "agent-orchestrator"))
        # asking for the repo by name gives the very same path
        self.assertEqual(worker.repo_path("agent-orchestrator"),
                         os.path.join(home, "agent-orchestrator"))
        self.assertNotIn("agent-orchestrator/agent-orchestrator",
                         worker.repo_path(""))

    def test_a_holding_directory_and_a_bare_home_both_resolve(self):
        cases = (("/repos", "/repos/agent-orchestrator"),
                 ("~", "/home/op/agent-orchestrator"),
                 ("~/fleet-run", "/home/op/fleet-run/agent-orchestrator"),
                 ("~/agent-orchestrator", "/home/op/agent-orchestrator"))
        for root, expected in cases:
            worker = admin.AdminExecutor(repo_root=root, home="/home/op")
            self.assertEqual(worker.repo_path(""), expected, root)

    def test_a_relative_root_is_refused(self):
        worker = admin.AdminExecutor(repo_root="repos")
        with self.assertRaises(admin.AdminError):
            worker.repo_path("")


class TestPlainWords(unittest.TestCase):
    """The card must read like a sentence, not like a shell command."""

    def test_every_risky_action_has_a_plain_sentence(self):
        self.assertEqual(admin.plain_summary("restart", {"service": "fleet-cockpit"}),
                         "Restart fleet-cockpit on vivobook")
        self.assertEqual(admin.plain_summary("push"),
                         "Push agent-orchestrator commits to main via worker-1 "
                         "after the privacy scan")
        self.assertIn("Activate c7dfa73 across vivobook, worker1, oracle-main",
                      admin.plain_summary("activate", {"sha": SHA}))
        self.assertIn("Apply the finished patch for t-9 to agent-orchestrator",
                      admin.plain_summary("apply", {"task": "t-9"}))
        self.assertEqual(
            admin.plain_summary("remote", {"host": "oracle-main-fleet",
                                           "command": "systemctl --user status fleet-runner"}),
            "Run a command on oracle-main as fleet: "
            "systemctl --user status fleet-runner")
        self.assertEqual(
            admin.plain_summary("remote", {"host": "oracle-worker-1",
                                           "command": "uptime"}),
            "Run a command on oracle-worker-1 as ubuntu: uptime")

    def test_a_safe_action_has_no_card(self):
        with self.assertRaises(admin.AdminError):
            admin.plain_summary("status", {})

    def test_a_restart_card_names_the_machine_the_cockpit_runs_on(self):
        # ``--cockpit-host`` decides it: a cockpit on worker-1 must never hand
        # the human a card that says vivobook.
        self.assertEqual(
            admin.plain_summary("restart", {"service": "fleet-cockpit"},
                                local_host="oracle-worker-1"),
            "Restart fleet-cockpit on oracle-worker-1")
        # unset keeps the machine every install starts on
        self.assertEqual(
            admin.plain_summary("restart", {"service": "fleet-queue"},
                                local_host=""),
            "Restart fleet-queue on vivobook")


class TestConfirmBoard(unittest.TestCase):
    """One pending card per conversation, single-use, time-limited."""

    def setUp(self):
        self.now = 1000.0
        self.waits = ConfirmWaits(clock=lambda: self.now)
        self.board = admin.ConfirmBoard(ttl=600.0, clock=lambda: self.now,
                                        waits=self.waits)

    def prepare(self, conversation="c1"):
        return self.board.prepare(conversation, "restart",
                                  "Restart fleet-cockpit on vivobook",
                                  {"service": "fleet-cockpit"})

    def test_a_prepared_card_is_what_the_api_publishes(self):
        view = self.prepare()
        self.assertEqual(view["status"], "pending")
        self.assertEqual(view["kind"], "restart")
        self.assertEqual(view["summary"], "Restart fleet-cockpit on vivobook")
        self.assertEqual(view["expires_in"], 600)
        self.assertNotIn("token", " ".join(view))
        self.assertEqual(self.board.pending("c1")["id"], view["id"])
        self.assertIsNone(self.board.pending("c2"))

    def test_a_pending_card_is_the_conversation_waiting(self):
        view = self.prepare()
        self.assertTrue(self.waits.waiting("c1"))
        self.now += 300.0
        self.assertEqual(self.waits.paused("c1"), 300.0)
        self.board.resolve("c1", view["id"], "approve")
        self.assertFalse(self.waits.waiting("c1"))
        self.assertEqual(self.waits.paused("c1"), 300.0)

    def test_an_expired_card_stops_the_wait_too(self):
        self.prepare()
        self.now += 601
        self.assertIsNone(self.board.pending("c1"))
        self.assertFalse(self.waits.waiting("c1"))

    def test_only_one_card_per_conversation(self):
        self.prepare()
        with self.assertRaises(admin.AdminError) as caught:
            self.prepare()
        self.assertEqual(caught.exception.status, 409)

    def test_approve_and_cancel_are_single_use(self):
        view = self.prepare()
        resolved = self.board.resolve("c1", view["id"], "approve")
        self.assertEqual(resolved["status"], "approved")
        self.assertIsNone(self.board.pending("c1"))
        with self.assertRaises(admin.AdminError) as caught:
            self.board.resolve("c1", view["id"], "approve")
        self.assertEqual(caught.exception.status, 409)
        other = self.prepare()
        self.assertEqual(self.board.resolve("c1", other["id"], "cancel")["status"],
                         "cancelled")

    def test_an_unknown_or_foreign_id_is_a_404(self):
        view = self.prepare("c1")
        with self.assertRaises(admin.AdminError) as caught:
            self.board.resolve("c2", view["id"], "approve")
        self.assertEqual(caught.exception.status, 404)
        with self.assertRaises(admin.AdminError) as caught:
            self.board.resolve("c1", "0" * 32, "approve")
        self.assertEqual(caught.exception.status, 404)
        with self.assertRaises(admin.AdminError) as caught:
            self.board.resolve("c1", view["id"], "maybe")
        self.assertEqual(caught.exception.status, 400)

    def test_an_expired_card_cancels_itself(self):
        view = self.prepare()
        self.now += 601
        self.assertIsNone(self.board.pending("c1"))
        with self.assertRaises(admin.AdminError) as caught:
            self.board.resolve("c1", view["id"], "approve")
        self.assertEqual(caught.exception.status, 409)

    def test_claim_runs_an_approved_card_exactly_once(self):
        view = self.prepare()
        self.board.resolve("c1", view["id"], "approve")
        entry, mine = self.board.claim("c1", view["id"])
        self.assertTrue(mine)
        self.assertEqual(entry["kind"], "restart")
        _, again = self.board.claim("c1", view["id"])
        self.assertFalse(again)
        done = self.board.finish("c1", view["id"], "done", "fleet-cockpit: active")
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["output"], "fleet-cockpit: active")

    def test_a_cancelled_card_is_never_executed(self):
        view = self.prepare()
        self.board.resolve("c1", view["id"], "cancel")
        entry, mine = self.board.claim("c1", view["id"])
        self.assertFalse(mine)
        self.assertEqual(entry["status"], "cancelled")

    def test_settled_cards_are_pruned_but_a_fresh_answer_survives(self):
        # An answered card stays readable for the helper's own poll, then goes.
        view = self.prepare()
        self.board.resolve("c1", view["id"], "approve")
        self.board.finish("c1", view["id"], "done", "ok")
        self.now += 30.0
        self.assertEqual(self.board.status("c1", view["id"])["status"], "done")
        self.now += 601.0
        with self.assertRaises(admin.AdminError) as caught:
            self.board.status("c1", view["id"])
        self.assertEqual(caught.exception.status, 404)
        self.assertEqual(self.board._entries, {})
        self.assertEqual(self.board._conversations, {})

    def test_the_board_does_not_grow_over_many_settled_cards(self):
        for index in range(50):
            view = self.prepare("c%d" % index)
            self.board.resolve("c%d" % index, view["id"], "cancel")
            self.now += 20.0
        self.assertLess(len(self.board._entries), 40)


class _WaitsRecorder:
    """The turn clock a board is handed: records every begin/end."""

    def __init__(self):
        self.calls = []

    def begin(self, conversation_id):
        self.calls.append(("begin", str(conversation_id)))

    def end(self, conversation_id):
        self.calls.append(("end", str(conversation_id)))


class TestAutoPreparedCard(unittest.TestCase):
    """A policy-approved card is born approved: no card, no phone, no wait."""

    def board(self):
        self.pings = []
        self.waits = _WaitsRecorder()
        return admin.ConfirmBoard(waits=self.waits,
                                  notify=lambda card: self.pings.append(card))

    def test_an_auto_card_is_approved_at_once_and_never_pending(self):
        board = self.board()
        card = board.prepare_auto("c-boss", "activate", "Activate c7dfa73",
                                  {"sha": SHA})
        self.assertEqual(card["status"], "approved")
        self.assertIsNone(board.pending("c-boss"))
        self.assertEqual(board.status("c-boss", card["id"])["status"], "approved")
        self.assertEqual(board.view(board._entries[card["id"]])["status"],
                         "approved")
        # no phone alert and no paused turn clock: nobody has anything to answer
        self.assertEqual(self.pings, [])
        self.assertEqual(self.waits.calls, [])

    def test_an_auto_card_is_claimed_run_and_finished_exactly_once(self):
        board = self.board()
        card = board.prepare_auto("c-boss", "push", "Push main", {})
        entry, mine = board.claim("c-boss", card["id"])
        self.assertTrue(mine)
        self.assertEqual(entry["status"], "running")
        self.assertFalse(board.claim("c-boss", card["id"])[1])
        view = board.finish("c-boss", card["id"], "done", "pushed")
        self.assertEqual((view["status"], view["output"]), ("done", "pushed"))
        # a resolved auto card never shows up as a pending card either
        self.assertIsNone(board.pending("c-boss"))

    def test_an_auto_card_is_never_answered_by_a_second_human(self):
        board = self.board()
        card = board.prepare_auto("c-boss", "apply", "Apply the patch", {})
        with self.assertRaises(admin.AdminError) as caught:
            board.resolve("c-boss", card["id"], "cancel")
        self.assertEqual(caught.exception.status, 409)

    def test_a_pending_card_still_blocks_a_second_card(self):
        board = self.board()
        board.prepare("c-boss", "restart", "Restart fleet-queue on vivobook",
                      {"service": "fleet-queue"})
        with self.assertRaises(admin.AdminError) as caught:
            board.prepare_auto("c-boss", "activate", "Activate c7dfa73",
                               {"sha": SHA})
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(len(self.pings), 1)   # only the human's own card


class TestAutoApproval(unittest.TestCase):
    """Which requests the boss conversation may run with no card at all."""

    BOSS = {"id": "c-boss", "pinned": True, "project": admin.PUSH_REPO}
    SHA = "c7dfa73315f2b3871ef9e39362a4c333a451e2ec"

    def test_the_auto_approved_verbs_are_exactly_apply_push_rebase_and_activate(self):
        self.assertEqual(admin.AUTO_APPROVE_ACTIONS,
                         frozenset({"apply", "push", "rebase", "activate"}))
        self.assertNotIn("remote", admin.AUTO_APPROVE_ACTIONS)
        self.assertNotIn("restart", admin.AUTO_APPROVE_ACTIONS)

    def test_apply_push_and_activate_are_auto_approved_in_the_boss(self):
        cases = (("apply", {"task": "t-ready"}),
                 ("push", {}),
                 ("push", {"repo": admin.PUSH_REPO, "branch": "main"}),
                 ("activate", {"sha": self.SHA}))
        for action, detail in cases:
            self.assertTrue(admin.is_auto_approved(action, detail,
                                                   conversation=self.BOSS),
                            (action, detail))

    def test_a_boss_with_no_project_is_still_auto_approved(self):
        boss = {"id": "c-boss", "pinned": True}
        self.assertTrue(admin.is_auto_approved("push", {}, conversation=boss))
        self.assertTrue(admin.is_auto_approved(
            "activate", {"sha": self.SHA}, conversation=boss))

    def test_restart_and_remote_never_auto_approve(self):
        for action in ("restart", "remote", "status", "runners", "", "PUSH"):
            self.assertFalse(admin.is_auto_approved(action, {},
                                                    conversation=self.BOSS),
                             action)

    def test_another_project_is_just_a_normal_card(self):
        for project in ("bossproj", "bpfilter", "hami"):
            boss = {"id": "c-boss", "pinned": True, "project": project}
            self.assertFalse(admin.is_auto_approved("push", {},
                                                    conversation=boss), project)
        self.assertFalse(admin.is_auto_approved(
            "apply", {"repo": "bpfilter", "task": "t-ready"},
            conversation=self.BOSS))
        self.assertFalse(admin.is_auto_approved(
            "activate", {"sha": self.SHA, "repo": "hami"},
            conversation=self.BOSS))

    def test_an_unpinned_conversation_never_auto_approves(self):
        for pinned in (False, None, "true", 1):
            self.assertFalse(admin.is_auto_approved(
                "push", {}, conversation={"pinned": pinned,
                                          "project": admin.PUSH_REPO}), pinned)

    def test_only_main_is_auto_pushed(self):
        self.assertFalse(admin.is_auto_approved("push", {"branch": "dev"},
                                                conversation=self.BOSS))
        self.assertFalse(admin.is_auto_approved(
            "push", {"branch": admin.PUSH_REPO}, conversation=self.BOSS))
        self.assertTrue(admin.is_auto_approved("push", {"branch": "main"},
                                              conversation=self.BOSS))

    def test_an_apply_whose_task_belongs_elsewhere_gets_a_card(self):
        for record in ({"id": "t-ready", "project": "bpfilter"},
                       {"id": "t-ready", "repo": "hami"}):
            ops = FakeOps(tasks={"t-ready": record})
            self.assertFalse(admin.is_auto_approved(
                "apply", {"task": "t-ready"}, conversation=self.BOSS, ops=ops),
                record)
        mine = FakeOps(tasks={"t-ready": {"id": "t-ready",
                                          "project": admin.PUSH_REPO}})
        self.assertTrue(admin.is_auto_approved(
            "apply", {"task": "t-ready"}, conversation=self.BOSS, ops=mine))
        self.assertEqual(mine.calls, [("task", "t-ready")])
        # a record that names no project at all says nothing against it
        quiet = FakeOps(tasks={"t-ready": {"id": "t-ready", "project": ""}})
        self.assertTrue(admin.is_auto_approved(
            "apply", {"task": "t-ready"}, conversation=self.BOSS, ops=quiet))

    def test_an_unreadable_task_fails_closed_into_a_card(self):
        ops = FakeOps(tasks={})          # every read of it is a 404
        self.assertFalse(admin.is_auto_approved(
            "apply", {"task": "t-gone"}, conversation=self.BOSS, ops=ops))

    def test_an_apply_with_no_task_never_reaches_the_queue(self):
        ops = FakeOps()
        self.assertTrue(admin.is_auto_approved("apply", {}, conversation=self.BOSS,
                                              ops=ops))
        self.assertEqual(ops.calls, [])

    def test_the_hard_rules_still_run_first(self):
        # Every one of these is refused by check_action before anybody asks
        # whether a human is needed -- and none of them is auto-approved.
        refused = (
            ("push", {"repo": "bpfilter"}),
            ("push", {"repo": "hami"}),
            ("push", {"repo": "Myprod"}),
            ("push", {"branch": "dev"}),
            ("push", {"host": "oracle-main-fleet"}),
            ("remote", {"host": "oracle-worker-1", "command": "sudo ls"}),
            ("remote", {"host": "oracle-main-fleet", "user": "root",
                        "command": "ls"}),
            ("remote", {"host": "oracle-worker-1", "command": "cat ~/.ssh/id_rsa"}),
            ("apply", {"task": "../../etc/passwd"}),
            ("apply", {"task": "t-ready", "message": "Generated with Claude"}),
            ("restart", {"service": "nginx"}),
            ("activate", {"sha": "not-a-sha"}),
        )
        for action, detail in refused:
            with self.assertRaises((admin.AdminError, admin.AdminDenied),
                                   msg="%r %r was not refused" % (action, detail)):
                admin.check_action(action, detail)
        # the same answers a human's card would get: a forbidden push is never
        # auto-approved either, whatever the conversation
        self.assertFalse(admin.is_auto_approved("push", {"repo": "bpfilter"},
                                                conversation=self.BOSS))
        self.assertFalse(admin.is_auto_approved("remote", {}, conversation=self.BOSS))


class TestConfirmCardWait(unittest.TestCase):
    """A card is answerable for a whole hour, and the wait is not the agent."""

    def test_the_default_card_ttl_is_one_hour(self):
        self.assertEqual(admin.DEFAULT_CONFIRM_TTL, 3600.0)
        now = 5000.0
        board = admin.ConfirmBoard(clock=lambda: now)
        view = board.prepare("c1", "restart", "Restart fleet-cockpit on vivobook")
        self.assertEqual(view["expires_in"], 3600)

    def test_a_card_survives_fifty_nine_minutes_and_expires_after_sixty(self):
        now = 5000.0
        board = admin.ConfirmBoard(clock=lambda: now)
        view = board.prepare("c1", "restart", "Restart fleet-cockpit on vivobook")
        now += 3540.0
        self.assertEqual(board.pending("c1")["id"], view["id"])
        self.assertEqual(board.resolve("c1", view["id"], "approve")["status"],
                         "approved")
        second = board.prepare("c2", "restart", "Restart fleet-queue on vivobook")
        now += 3599.0
        self.assertEqual(board.pending("c2")["id"], second["id"])
        now += 2.0
        self.assertIsNone(board.pending("c2"))

    def test_an_hour_on_a_card_is_the_human_thinking_not_the_agent_working(self):
        now = 5000.0
        waits = ConfirmWaits(clock=lambda: now)
        board = admin.ConfirmBoard(clock=lambda: now, waits=waits)
        view = board.prepare("c1", "restart", "Restart fleet-cockpit on vivobook")
        now += 3600.0
        self.assertTrue(waits.waiting("c1"))
        self.assertEqual(waits.paused("c1"), 3600.0)
        board.resolve("c1", view["id"], "approve")
        self.assertFalse(waits.waiting("c1"))
        self.assertEqual(waits.paused("c1"), 3600.0)

    def test_a_card_is_never_waited_on_inside_one_hour_long_tool_call(self):
        numbers = script_constants()
        # A card may stay open an hour -- that is the human thinking -- but one
        # call of the helper looks for the answer only briefly, and no window a
        # caller can ask for goes past the safe bound.
        self.assertEqual(admin.DEFAULT_CONFIRM_TTL, 3600.0)
        self.assertLessEqual(numbers["CONFIRM_WAIT"], 180.0)
        self.assertLessEqual(numbers["CONFIRM_MAX_WAIT"], 180.0)
        self.assertLessEqual(numbers["CONFIRM_WAIT"], numbers["CONFIRM_MAX_WAIT"])
        self.assertLess(numbers["CONFIRM_WAIT"], admin.DEFAULT_CONFIRM_TTL)
        # one poll never holds a socket for anything like the whole window
        self.assertGreaterEqual(numbers["POLL_TIMEOUT"], 1.0)
        self.assertLessEqual(numbers["POLL_TIMEOUT"], 60.0)
        self.assertLessEqual(numbers["POLL_TIMEOUT"], numbers["CONFIRM_WAIT"])
        self.assertLessEqual(numbers["POLL"], 5.0)
        self.assertIn("timeout=POLL_TIMEOUT", admin.FLEET_ADMIN_SCRIPT)

    def test_the_servers_card_ttl_follows_the_board_default(self):
        parser_default = cockpit_server.DEFAULT_CONFIRM_TTL
        self.assertEqual(parser_default, 3600.0)


class _PingStub:
    """A loopback ntfy: records every publish and answers with one status."""

    def __init__(self, status=200, delay=0.0, topic="fleet-confirm-topic"):
        self.status = status
        self.delay = delay
        self.topic = topic
        self.publishes = []
        self._lock = threading.Lock()
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                try:
                    body = json.loads(raw.decode("utf-8") or "{}")
                except ValueError:
                    body = {}
                with stub._lock:
                    stub.publishes.append({"path": self.path,
                                           "headers": dict(self.headers),
                                           "body": body, "raw": raw})
                if stub.delay:
                    time.sleep(stub.delay)
                self.send_response(stub.status)
                self.send_header("Content-Length", "0")
                self.end_headers()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()

    @property
    def port(self):
        return self.server.server_address[1]

    @property
    def url(self):
        return "http://127.0.0.1:%d/%s" % (self.port, self.topic)

    def count(self):
        with self._lock:
            return len(self.publishes)

    def wait_for(self, count, timeout=10.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.count() >= count:
                return True
            time.sleep(0.02)
        return False

    def publish(self, index=-1):
        with self._lock:
            return self.publishes[index]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class TestConfirmPing(unittest.TestCase):
    """The phone alert of a prepared card: best effort, off-thread, silent."""

    def setUp(self):
        self.directory = tempfile.mkdtemp(prefix="fleet-ping-")
        self.addCleanup(shutil.rmtree, self.directory, True)

    def secret_file(self, name, content, mode=0o600):
        path = os.path.join(self.directory, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content + "\n")
        os.chmod(path, mode)
        return path

    def absent_token(self):
        """No bearer token file at all, so the url's own auth decides."""
        return os.path.join(self.directory, "absent.token")

    def ping(self, url="", url_file="", token_file=None, environ=None):
        return admin.ConfirmPing(url=url, url_file=url_file,
                                 token_file=token_file or self.absent_token(),
                                 environ={} if environ is None else environ)

    # -- what goes on the wire ---------------------------------------------

    def test_a_card_is_published_as_json_to_the_servers_base_url(self):
        stub = _PingStub()
        self.addCleanup(stub.close)
        ping = self.ping(environ={"FLEET_NOTIFY_URL": stub.url})
        self.assertTrue(ping.deliver({"summary": "Restart fleet-queue on vivobook"}))
        self.assertEqual(stub.count(), 1)
        publish = stub.publish()
        self.assertEqual(publish["path"], "/")  # the topic is in the body only
        self.assertEqual(publish["body"]["topic"], stub.topic)
        self.assertEqual(publish["body"]["title"], "fleet confirm")
        self.assertEqual(publish["body"]["priority"], 4)
        self.assertEqual(publish["body"]["message"],
                         "Restart fleet-queue on vivobook")
        self.assertIn("application/json",
                      publish["headers"].get("Content-Type", ""))
        self.assertNotIn("Authorization", publish["headers"])

    def test_an_explicit_url_is_used_when_the_environment_is_silent(self):
        stub = _PingStub()
        self.addCleanup(stub.close)
        ping = self.ping(url=stub.url, environ={})
        self.assertTrue(ping.deliver({"summary": "Restart fleet-cockpit on vivobook"}))
        self.assertEqual(stub.count(), 1)

    def test_a_url_file_is_read_and_its_own_credentials_are_basic_auth(self):
        stub = _PingStub()
        self.addCleanup(stub.close)
        secret = "pw-" + "a" * 20
        url = "http://operator:%s@127.0.0.1:%d/%s" % (secret, stub.port, stub.topic)
        path = self.secret_file("notify.url", url)
        ping = admin.ConfirmPing(url_file=path, token_file=self.absent_token(),
                                 environ={})
        self.assertTrue(ping.deliver({"summary": "Restart fleet-cockpit on vivobook"}))
        publish = stub.publish()
        expected = base64.b64encode(("operator:" + secret).encode()).decode("ascii")
        self.assertEqual(publish["headers"].get("Authorization"), "Basic " + expected)
        self.assertNotIn(secret.encode("utf-8"), publish["raw"])
        self.assertNotIn(b"operator:", publish["raw"])

    def test_a_bearer_token_file_is_used_when_the_url_has_no_credentials(self):
        stub = _PingStub()
        self.addCleanup(stub.close)
        token = "tk-" + "b" * 24
        token_path = self.secret_file("notify.token", token)
        url_path = self.secret_file("notify.url", stub.url)
        ping = admin.ConfirmPing(url_file=url_path, token_file=token_path,
                                 environ={})
        self.assertTrue(ping.deliver({"summary": "Activate c7dfa73"}))
        publish = stub.publish()
        self.assertEqual(publish["headers"].get("Authorization"), "Bearer " + token)
        self.assertNotIn(token.encode("utf-8"), publish["raw"])

    # -- config that must be refused ---------------------------------------

    def test_a_url_file_other_users_can_read_refuses_the_alert(self):
        stub = _PingStub()
        self.addCleanup(stub.close)
        path = self.secret_file("notify.url", stub.url, mode=0o614)
        ping = admin.ConfirmPing(url_file=path, token_file=self.absent_token(),
                                 environ={})
        self.assertFalse(ping.deliver({"summary": "Restart fleet-cockpit on vivobook"}))
        self.assertEqual(stub.count(), 0)

    def test_a_token_file_other_users_can_read_refuses_the_alert(self):
        stub = _PingStub()
        self.addCleanup(stub.close)
        token_path = self.secret_file("notify.token", "tk-" + "c" * 24, mode=0o640)
        url_path = self.secret_file("notify.url", stub.url)
        ping = admin.ConfirmPing(url_file=url_path, token_file=token_path,
                                 environ={})
        self.assertFalse(ping.deliver({"summary": "Restart fleet-cockpit on vivobook"}))
        self.assertEqual(stub.count(), 0)

    def test_a_directory_where_the_url_file_belongs_refuses_the_alert(self):
        directory = os.path.join(self.directory, "notify.url")
        os.makedirs(directory, mode=0o700, exist_ok=True)
        ping = admin.ConfirmPing(url_file=directory,
                                 token_file=self.absent_token(), environ={})
        self.assertFalse(ping.deliver({"summary": "Restart it"}))

    def test_without_any_configuration_nothing_is_sent(self):
        ping = admin.ConfirmPing(url_file=os.path.join(self.directory, "absent"),
                                 token_file=self.absent_token(), environ={})
        self.assertFalse(ping.deliver({"summary": "Restart fleet-cockpit on vivobook"}))
        board = admin.ConfirmBoard(clock=lambda: 1000.0, notify=ping)
        view = board.prepare("c1", "restart", "Restart fleet-cockpit on vivobook")
        self.assertEqual(view["status"], "pending")

    def test_an_unreachable_phone_never_costs_the_card_anything(self):
        port = closed_port()
        ping = self.ping(environ={
            "FLEET_NOTIFY_URL": "http://127.0.0.1:%d/fleet-unreachable" % port})
        board = admin.ConfirmBoard(clock=lambda: 1000.0, notify=ping)
        view = board.prepare("c1", "restart", "Restart fleet-cockpit on vivobook")
        self.assertEqual(view["status"], "pending")
        self.assertEqual(board.pending("c1")["id"], view["id"])
        ping.join(10.0)
        self.assertFalse(ping.deliver({"summary": "Restart fleet-cockpit on vivobook"}))

    # -- the card path -----------------------------------------------------

    def test_preparing_a_card_never_waits_for_the_phone(self):
        stub = _PingStub(delay=1.0)
        self.addCleanup(stub.close)
        ping = self.ping(environ={"FLEET_NOTIFY_URL": stub.url})
        board = admin.ConfirmBoard(clock=lambda: 1000.0, notify=ping)
        started = time.time()
        view = board.prepare("c1", "restart", "Restart fleet-cockpit on vivobook")
        elapsed = time.time() - started
        self.assertLess(elapsed, 0.5)  # the alert is somebody else's latency
        self.assertEqual(view["status"], "pending")
        ping.join(10.0)
        self.assertTrue(stub.wait_for(1, 10.0))
        self.assertEqual(stub.publish()["body"]["message"],
                         "Restart fleet-cockpit on vivobook")

    def test_a_broken_notifier_cannot_fail_the_card(self):
        def explode(card):
            raise RuntimeError("no phone")
        board = admin.ConfirmBoard(clock=lambda: 1000.0, notify=explode)
        view = board.prepare("c1", "restart", "Restart fleet-cockpit on vivobook")
        self.assertEqual(view["status"], "pending")
        self.assertIsNotNone(board.pending("c1"))

    def test_a_refused_publish_is_silent_about_where_it_went(self):
        stub = _PingStub(status=403)
        self.addCleanup(stub.close)
        ping = self.ping(environ={"FLEET_NOTIFY_URL": stub.url})
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            sent = ping.deliver({"summary": "Restart fleet-cockpit on vivobook"})
        self.assertFalse(sent)
        self.assertEqual(stub.count(), 1)  # one attempt: never a retry
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(err.getvalue(), "")
        self.assertNotIn(stub.topic, repr(ping))
        self.assertNotIn("127.0.0.1", repr(ping))

    def test_nothing_about_the_alert_leaks_into_a_card_or_a_log(self):
        stub = _PingStub()
        self.addCleanup(stub.close)
        secret = "pw-" + "d" * 20
        url = "http://operator:%s@127.0.0.1:%d/%s" % (secret, stub.port, stub.topic)
        path = self.secret_file("notify.url", url)
        ping = admin.ConfirmPing(url_file=path, token_file=self.absent_token(),
                                 environ={})
        board = admin.ConfirmBoard(clock=lambda: 1000.0, notify=ping)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            view = board.prepare("c1", "restart", "Restart fleet-cockpit on vivobook")
            ping.join(10.0)
        self.assertTrue(stub.wait_for(1, 10.0))
        seen = "\n".join((json.dumps(view), out.getvalue(), err.getvalue(),
                           repr(ping)))
        self.assertNotIn(stub.topic, seen)
        self.assertNotIn(secret, seen)
        self.assertNotIn("127.0.0.1:%d" % stub.port, seen)


class _PollStub:
    """A loopback cockpit whose pending route answers from a script.

    ``answers`` is a list of ``(status, doc)`` served in order; the last one
    repeats, so a test can stall the card for as long as it likes.
    """

    def __init__(self, answers):
        self.answers = list(answers)
        self.polls = 0
        self.posts = 0
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _answer(self, status, doc):
                body = json.dumps(doc).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                stub.posts += 1
                self._answer(202, {"ok": False, "status": "pending",
                                   "confirm": {"id": "c0ffee",
                                               "summary": "Restart the thing"}})

            def do_GET(self):
                stub.polls += 1
                if len(stub.answers) > 1:
                    status, doc = stub.answers.pop(0)
                else:
                    status, doc = stub.answers[0]
                self._answer(status, doc)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()

    @property
    def url(self):
        return "http://127.0.0.1:%d" % self.server.server_address[1]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class TestHelperPolling(unittest.TestCase):
    """The helper's wait: short looks at a card, never one hour-long call."""

    def setUp(self):
        self.module = helper_module()

    def run_helper(self, stub, confirm_wait=1.0, poll=0.05, args=None):
        self.module["CONFIRM_WAIT"] = float(confirm_wait)
        self.module["POLL"] = float(poll)
        out, err = io.StringIO(), io.StringIO()
        argv = list(args or ["restart", "--service", "fleet-cockpit"])
        with fake_env(FLEET_ADMIN_URL=stub.url,
                      FLEET_ADMIN_TOKEN="t0ken-" + "e" * 20,
                      FLEET_ADMIN_CONVERSATION="c-boss"), \
                contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            try:
                code = self.module["main"](argv)
            except SystemExit as stopped:      # a refusal, in the helper's own terms
                code = stopped.code
        return code, out.getvalue(), err.getvalue()

    def test_a_card_nobody_answers_is_reported_pending_not_cancelled(self):
        stub = _PollStub([(200, {"confirm": "c0ffee", "status": "pending"})])
        self.addCleanup(stub.close)
        code, out, err = self.run_helper(stub, confirm_wait=1.0)
        # 3, not 1: nobody said no, so nothing was cancelled and the human can
        # answer the very same card later
        self.assertEqual(code, 3, err)
        self.assertIn("still pending: confirm_id=c0ffee", out)
        self.assertIn("fleet-admin wait --confirm-id c0ffee", out)
        self.assertNotIn("Cancelled by user", out)
        self.assertGreater(stub.polls, 1)  # it kept looking, then it stopped

    def test_no_wait_looks_once_and_names_the_card(self):
        stub = _PollStub([(200, {"confirm": "c0ffee", "status": "pending"})])
        self.addCleanup(stub.close)
        code, out, err = self.run_helper(stub, confirm_wait=60.0,
                                         args=["restart", "--service",
                                               "fleet-cockpit", "--no-wait"])
        self.assertEqual(code, 3, err)
        self.assertEqual(stub.polls, 1)   # one look, no waiting at all
        self.assertIn("confirm_id=c0ffee", out)

    def test_an_existing_confirm_id_is_looked_at_without_asking_again(self):
        stub = _PollStub([(200, {"confirm": "c0ffee", "status": "done",
                                 "output": "fleet-cockpit: active"})])
        self.addCleanup(stub.close)
        code, out, err = self.run_helper(stub, args=["wait", "--confirm-id",
                                                     "c0ffee"])
        self.assertEqual(code, 0, err)
        self.assertIn("fleet-cockpit: active", out)
        # no second card and no second action: the call only reads the board
        self.assertEqual(stub.posts, 0)
        self.assertEqual(stub.polls, 1)

    def test_the_window_a_caller_asks_for_is_capped(self):
        stub = _PollStub([(200, {"confirm": "c0ffee", "status": "pending"})])
        self.addCleanup(stub.close)
        self.module["CONFIRM_MAX_WAIT"] = 0.0   # the cap, shrunk for the test
        started = time.time()
        code, out, err = self.run_helper(stub, args=["restart", "--service",
                                                     "fleet-cockpit",
                                                     "--wait", "3600"])
        self.assertEqual(code, 3, err)
        self.assertEqual(stub.polls, 1)         # the hour was cut to nothing
        self.assertLess(time.time() - started, 10.0)
        self.assertIn("confirm_id=c0ffee", out)

    def test_a_wait_that_is_not_a_number_is_refused(self):
        stub = _PollStub([(200, {"confirm": "c0ffee", "status": "pending"})])
        self.addCleanup(stub.close)
        code, out, err = self.run_helper(stub, args=["restart", "--service",
                                                     "fleet-cockpit",
                                                     "--wait", "soon"])
        self.assertEqual(code, 2)
        self.assertIn("--wait needs a number of seconds", err)
        self.assertEqual(stub.polls, 0)

    def test_waiting_without_a_card_is_refused(self):
        stub = _PollStub([(200, {"confirm": "c0ffee", "status": "pending"})])
        self.addCleanup(stub.close)
        code, out, err = self.run_helper(stub, args=["wait"])
        self.assertEqual(code, 2)
        self.assertIn("wait needs --confirm-id", err)

    def test_a_stalled_cockpit_is_retried_rather_than_failed(self):
        stub = _PollStub([(503, {"error": "busy"}),
                          (200, {"confirm": "c0ffee", "status": "done",
                                 "output": "fleet-cockpit: active"})])
        self.addCleanup(stub.close)
        code, out, err = self.run_helper(stub)
        self.assertEqual(code, 0, err)
        self.assertIn("fleet-cockpit: active", out)
        self.assertEqual(stub.polls, 2)

    def test_an_expired_card_ends_the_wait_without_running_anything(self):
        stub = _PollStub([(404, {"error": "unknown or expired confirmation"})])
        self.addCleanup(stub.close)
        code, out, err = self.run_helper(stub)
        self.assertEqual(code, 1, err)
        self.assertIn("Cancelled by user", out)
        self.assertNotIn("unknown or expired", out)

    def test_the_approval_is_printed_through(self):
        stub = _PollStub([(200, {"confirm": "c0ffee", "status": "approved"}),
                          (200, {"confirm": "c0ffee", "status": "done",
                                 "output": "fleet-cockpit: restart handed over"})])
        self.addCleanup(stub.close)
        code, out, err = self.run_helper(stub)
        self.assertEqual(code, 0, err)
        self.assertIn("fleet-cockpit: restart handed over", out)


class TestAdminTokens(unittest.TestCase):
    def test_a_token_is_stable_per_conversation_and_digest_lookup(self):
        tokens = admin.AdminTokens()
        first = tokens.token_for("c1")
        self.assertEqual(first, tokens.token_for("c1"))
        second = tokens.token_for("c2")
        self.assertNotEqual(first, second)
        self.assertEqual(tokens.conversation_for(tokens.digest(first)), "c1")
        self.assertEqual(tokens.conversation_for(tokens.digest(second)), "c2")
        self.assertIsNone(tokens.conversation_for(tokens.digest("nope")))
        self.assertEqual(len(first), 64)
        self.assertNotIn(first, (second,))


class TestSafeActions(unittest.TestCase):
    """Read-only answers never need a card."""

    def test_read_only_actions_answer_immediately(self):
        ops = FakeOps()
        run = FakeRunner()
        worker = executor(ops=ops, run=run)
        self.assertIn("2 machine(s)", worker.run_safe("status"))
        self.assertIn("vivobook online", worker.run_safe("runners"))
        self.assertIn("provider=vibe", worker.run_safe("machines"))
        self.assertEqual(worker.run_safe("logs", {"task": "t-1"}), "log for t-1")
        self.assertEqual(run.calls, [])  # a safe action runs no command

    def test_logs_may_read_one_fleet_service_journal(self):
        run = FakeRunner([admin.CommandResult(0, "-- No entries --")])
        out = executor(run=run).run_safe("logs", {"service": "fleet-runner"})
        self.assertEqual(run.calls[0][:5],
                         ["journalctl", "--user", "-u", "fleet-runner.service", "-n"])
        self.assertIn("No entries", out)
        # nothing is started, stopped or written
        self.assertTrue(all("restart" not in arg and "start" not in arg
                            for arg in run.calls[0]))

    def test_a_risky_action_is_not_a_safe_one(self):
        worker = executor()
        with self.assertRaises(admin.AdminError):
            worker.run_safe("push", {})
        with self.assertRaises(admin.AdminError):
            worker.run_risky("status", {})

    def test_logs_needs_a_task_or_a_service(self):
        with self.assertRaises(admin.AdminError):
            executor().run_safe("logs", {})


class TestRemoteExecution(unittest.TestCase):
    """A remote command's exit code is never ignored and never printed raw."""

    def test_a_successful_command_answers_its_own_output(self):
        run = FakeRunner([admin.CommandResult(0, "up 3 days")])
        out = executor(run=run).run_risky("remote", {"host": "oracle-worker-1",
                                                    "command": "uptime"})
        self.assertEqual(out, "up 3 days")
        self.assertNotIn("CommandResult", out)
        self.assertEqual(run.calls[0][:2], ["ssh", "oracle-worker-1"])

    def test_a_failing_remote_command_fails_clearly(self):
        run = FakeRunner([admin.CommandResult(1, "", "systemctl: not found")])
        with self.assertRaises(admin.AdminError) as caught:
            executor(run=run).run_risky("remote", {"host": "oracle-worker-1",
                                                   "command": "systemctl status"})
        self.assertEqual(caught.exception.status, 502)
        self.assertIn("exit 1", caught.exception.message)
        self.assertIn("not found", caught.exception.message)
        self.assertNotIn("CommandResult", caught.exception.message)

    def test_the_fleet_user_on_oracle_main_and_the_alias_on_worker_one(self):
        run = FakeRunner([admin.CommandResult(0, "ok"), admin.CommandResult(0, "ok")])
        worker = executor(run=run)
        worker.run_risky("remote", {"host": "oracle-main-fleet",
                                    "command": "systemctl --user is-active fleet-runner"})
        worker.run_risky("remote", {"host": "oracle-worker-1", "command": "uptime"})
        self.assertEqual(run.calls[0][:2], ["ssh", "fleet@oracle-main-fleet"])
        self.assertEqual(run.calls[0][2], "systemctl --user is-active fleet-runner")
        self.assertEqual(run.calls[1][:2], ["ssh", "oracle-worker-1"])


class TestSelfRemote(unittest.TestCase):
    """A ``remote`` at this very host runs here, not through an ssh alias.

    ``oracle-worker-1`` is a name the tailnet resolves, not the box itself, so
    a cockpit running there could never ssh to its own host name. The command
    runs locally instead -- and every guard that ran before the ssh hop still
    runs before it: the host list, the login rule and ``check_text``.
    """

    def worker(self, run, **kwargs):
        kwargs.setdefault("local_host", "oracle-worker-1")
        return executor(run=run, home="/home/op", **kwargs)

    def test_the_cockpit_host_runs_the_command_here_with_no_ssh(self):
        run = FakeRunner([admin.CommandResult(0, "up 3 days")])
        out = self.worker(run).run_risky("remote", {"host": "oracle-worker-1",
                                                    "command": "uptime"})
        self.assertEqual(out, "up 3 days")
        self.assertEqual(run.calls, [["bash", "-lc", "uptime"]])
        self.assertFalse([call for call in run.argv() if call.startswith("ssh ")])

    def test_the_host_s_own_login_still_runs_here(self):
        run = FakeRunner([admin.CommandResult(0, "up 3 days")])
        self.worker(run).run_risky("remote", {"host": "oracle-worker-1",
                                              "user": "ubuntu",
                                              "command": "uptime"})
        self.worker(run).run_risky("remote", {"host": "oracle-worker-1",
                                              "user": "",
                                              "command": "uptime"})
        self.assertEqual(run.calls, [["bash", "-lc", "uptime"],
                                     ["bash", "-lc", "uptime"]])

    def test_another_host_is_still_reached_over_ssh(self):
        run = FakeRunner([admin.CommandResult(0, "ok")])
        worker = self.worker(run)
        worker.run_risky("remote", {"host": "oracle-main-fleet",
                                    "command": "uptime"})
        worker.run_risky("remote", {"host": "vivobook", "command": "uptime"})
        self.assertEqual(run.calls[0], ["ssh", "fleet@oracle-main-fleet", "uptime"])
        self.assertEqual(run.calls[1], ["ssh", "vivobook", "uptime"])

    def test_a_cockpit_on_another_host_still_sshes_to_worker_one(self):
        run = FakeRunner([admin.CommandResult(0, "up 3 days")])
        out = executor(run=run, home="/home/op").run_risky(
            "remote", {"host": "oracle-worker-1", "command": "uptime"})
        self.assertEqual(out, "up 3 days")
        self.assertEqual(run.calls, [["ssh", "oracle-worker-1", "uptime"]])

    def test_the_local_path_still_checks_the_command(self):
        run = FakeRunner()
        with self.assertRaises(admin.AdminDenied) as caught:
            self.worker(run)._remote("oracle-worker-1", "cat /etc/shadow")
        self.assertIn("not the cockpit's to touch", caught.exception.message)
        self.assertEqual(run.calls, [])

    def test_the_local_path_still_refuses_a_foreign_login(self):
        run = FakeRunner()
        with self.assertRaises(admin.AdminDenied) as caught:
            self.worker(run)._remote("oracle-worker-1", "uptime", user="root")
        self.assertIn("root", caught.exception.message)
        self.assertEqual(run.calls, [])
        with self.assertRaises(admin.AdminDenied):
            self.worker(run)._remote("oracle-worker-1", "uptime", user="fleet")
        self.assertEqual(run.calls, [])

    def test_the_local_path_still_refuses_an_unknown_host(self):
        run = FakeRunner()
        with self.assertRaises(admin.AdminError) as caught:
            self.worker(run)._remote("somewhere", "uptime")
        self.assertEqual(caught.exception.status, 400)
        self.assertEqual(run.calls, [])

    def test_the_local_run_is_a_dry_run_when_the_executor_is(self):
        # nothing is injected: the executor's own runner answers the dry run
        worker = admin.AdminExecutor(ops=FakeOps(), dry_run=True,
                                     local_host="oracle-worker-1",
                                     home="/home/op")
        out = worker.run_risky("remote", {"host": "oracle-worker-1",
                                         "command": "uptime"})
        self.assertEqual(out, "would run: bash -lc uptime")

    def test_the_local_run_carries_the_timeout_it_was_given(self):
        run = TimedRunner()
        self.worker(run)._remote("oracle-worker-1", "uptime", timeout=7)
        self.assertEqual(run.timeouts, [7.0])


class TestApplyExecution(unittest.TestCase):
    """An apply really applies the reviewed patch, then commits it signed off."""

    def test_the_ready_patch_lands_and_is_committed_signed_off(self):
        fixture = ReadyTask(self)
        ops = fixture.ops()
        before = fixture.head()
        worker = admin.AdminExecutor(ops=ops, repo_root=fixture.root,
                                     home="/home/op")
        out = worker.run_risky("apply", {"task": "t-ready"})
        self.assertNotEqual(fixture.head(), before)
        self.assertEqual(fixture.log("%an <%ae>"),
                         "%s <%s>" % (admin.COMMIT_NAME, admin.COMMIT_EMAIL))
        self.assertEqual(fixture.log("%cn <%ce>"),
                         "%s <%s>" % (admin.COMMIT_NAME, admin.COMMIT_EMAIL))
        body = fixture.log("%B")
        self.assertIn(admin.SIGN_OFF, [line.strip() for line in body.splitlines()])
        self.assertIn("t-ready", out)
        with open(fixture.path, "r", encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "one\ntwo\n")
        # the task was checked for readiness before anything was written
        self.assertEqual(ops.calls[:2], [("task", "t-ready"), ("export", "t-ready")])

    def test_a_repository_with_staged_changes_is_refused_before_the_patch(self):
        # ``git apply --index`` would stage onto the index and the signed-off
        # commit would carry -- and the review record would bless -- files no
        # reviewer ever saw.
        fixture = ReadyTask(self)
        with open(os.path.join(fixture.repo, "stray.txt"), "w",
                  encoding="utf-8") as handle:
            handle.write("not part of any reviewed patch\n")
        git(["add", "stray.txt"], fixture.repo)
        worker = admin.AdminExecutor(ops=fixture.ops(), repo_root=fixture.root,
                                     home="/home/op")
        written = []
        worker._write_patch = lambda patch: written.append(patch) or ""
        commands = []
        local = worker._local

        def spy(argv, timeout=None):
            commands.append(" ".join(argv))
            return local(argv, timeout)

        worker._local = spy
        with self.assertRaises(admin.AdminDenied) as caught:
            worker.run_risky("apply", {"task": "t-ready"})
        self.assertIn("staged change", caught.exception.message)
        self.assertIn("stray.txt", caught.exception.message)
        # refused before the patch file existed and before git touched the
        # index: nothing applied, nothing committed
        self.assertEqual(written, [])
        self.assertEqual([line for line in commands
                          if " apply " in line or line.endswith("apply")], [])
        self.assertEqual(fixture.head(), fixture.base)
        with open(fixture.path, "r", encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "one\n")

    def test_a_task_that_is_not_ready_is_refused_before_the_repository(self):
        fixture = ReadyTask(self)
        for status in ("running", "escalated", "rejected", "queued"):
            worker = admin.AdminExecutor(ops=fixture.ops(status=status),
                                        repo_root=fixture.root)
            with self.assertRaises(admin.AdminError) as caught:
                worker.run_risky("apply", {"task": "t-ready"})
            self.assertEqual(caught.exception.status, 409)
            self.assertIn(status, caught.exception.message)
        self.assertEqual(fixture.head(), fixture.base)

    def test_a_patch_that_does_not_match_its_digest_is_refused(self):
        fixture = ReadyTask(self)
        worker = admin.AdminExecutor(ops=fixture.ops(digest="0" * 64),
                                     repo_root=fixture.root)
        with self.assertRaises(admin.AdminDenied) as caught:
            worker.run_risky("apply", {"task": "t-ready"})
        self.assertIn("digest", caught.exception.message)
        self.assertEqual(fixture.head(), fixture.base)

    def test_a_patch_carrying_a_secret_or_attribution_is_refused(self):
        fixture = ReadyTask(self)
        secret = FAKE_OPENAI_KEY + "\n"
        for patch, expected in (
                (("--- a/x\n+++ b/x\n+token = %s" % secret).encode("utf-8"),
                 "secret-shaped"),
                ("--- a/x\n+++ b/x\n+Co-Authored-By: Claude <noreply@anthropic.com>\n"
                 .encode("utf-8"), "attribution")):
            ops = fixture.ops(patch=patch)
            worker = admin.AdminExecutor(ops=ops, repo_root=fixture.root)
            with self.assertRaises(admin.AdminDenied) as caught:
                worker.run_risky("apply", {"task": "t-ready"})
            self.assertIn(expected, caught.exception.message)
            # the matched line itself never leaves the scan
            self.assertNotIn(FAKE_OPENAI_KEY, caught.exception.message)
        self.assertEqual(fixture.head(), fixture.base)

    def test_an_attributed_commit_message_is_refused(self):
        fixture = ReadyTask(self)
        worker = admin.AdminExecutor(ops=fixture.ops(), repo_root=fixture.root)
        with self.assertRaises(admin.AdminDenied):
            worker.run_risky("apply", {"task": "t-ready",
                                       "message": "feat: x\n\nGenerated with Claude Code"})
        self.assertEqual(fixture.head(), fixture.base)

    def test_a_patch_that_does_not_apply_stops_before_any_commit(self):
        fixture = ReadyTask(self)
        broken = (b"--- a/notes.txt\n+++ b/notes.txt\n@@ -1 +1 @@\n-nope\n+never\n")
        worker = admin.AdminExecutor(ops=fixture.ops(patch=broken),
                                     repo_root=fixture.root)
        with self.assertRaises(admin.AdminError) as caught:
            worker.run_risky("apply", {"task": "t-ready"})
        self.assertEqual(caught.exception.status, 502)
        self.assertEqual(fixture.head(), fixture.base)

    def test_the_task_is_marked_applied_once_the_commit_is_verified(self):
        fixture = ReadyTask(self)
        ops = fixture.ops()
        worker = admin.AdminExecutor(ops=ops, repo_root=fixture.root,
                                     home="/home/op")
        out = worker.run_risky("apply", {"task": "t-ready"})
        # the queue is told only after the commit, and last
        self.assertEqual(ops.calls[-1], ("mark_applied", "t-ready"))
        self.assertIn("queue: marked t-ready as applied", out)
        self.assertEqual(out.splitlines()[0],
                         "task t-ready: applied the reviewed patch on %s"
                         % fixture.base[:7])
        self.assertIn(fixture.head()[:7], out)

    def test_a_queue_that_refuses_the_applied_mark_is_a_warning_only(self):
        fixture = ReadyTask(self)
        ops = fixture.ops()

        def refuse(task_id):
            ops.calls.append(("mark_applied", task_id))
            raise admin.AdminError(502, "the queue is unreachable")

        ops.mark_applied = refuse
        worker = admin.AdminExecutor(ops=ops, repo_root=fixture.root,
                                     home="/home/op")
        out = worker.run_risky("apply", {"task": "t-ready"})
        self.assertEqual(ops.calls[-1], ("mark_applied", "t-ready"))
        self.assertIn("queue: warning: the queue is unreachable", out)
        # the already-committed apply is reported, never undone
        self.assertIn("applied the reviewed patch", out)
        self.assertEqual(fixture.log("%an <%ae>"),
                         "%s <%s>" % (admin.COMMIT_NAME, admin.COMMIT_EMAIL))
        with open(fixture.path, "r", encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "one\ntwo\n")

    def test_the_default_ops_marks_nothing_and_never_raises(self):
        self.assertIsNone(admin.AdminOps().mark_applied("t-ready"))


class TestPushExecution(unittest.TestCase):
    """The push scans, checks, syncs to worker-1, verifies it, then pushes."""

    def push(self, run, **kwargs):
        return executor(run=run, privacy_scan="/scan.sh",
                        **kwargs).run_risky("push", {})

    def matching(self, run, marker):
        return [" ".join(call) for call in run.calls if marker in " ".join(call)]

    def test_the_default_base_is_origin_main_so_no_commit_is_left_behind(self):
        run = PushFake()
        out = self.push(run)
        self.assertEqual(self.matching(run, "fetch -q origin"),
                         ["git -C /repos/agent-orchestrator fetch -q origin"])
        self.assertEqual(self.matching(run, "rev-list"),
                         ["git -C /repos/agent-orchestrator rev-list "
                          "origin/main..HEAD"])
        self.assertEqual(self.matching(run, "bundle create"),
                         ["git -C /repos/agent-orchestrator bundle create %s "
                          "origin/main..HEAD" % run.bundles[0]])
        self.assertFalse([call for call in run.argv() if "HEAD~1" in call])
        self.assertIn("base: origin/main", out)

    def test_the_scan_runs_over_the_exact_range_to_be_pushed(self):
        run = PushFake()
        out = self.push(run)
        self.assertEqual(self.matching(run, "/scan.sh"),
                         ["bash /scan.sh /repos/agent-orchestrator HEAD",
                          "bash /scan.sh /repos/agent-orchestrator origin/main"])
        self.assertIn("privacy scan: clean", out)

    def test_the_bundle_is_the_transfer_and_it_is_0600(self):
        run = PushFake()
        self.push(run)
        self.assertTrue(run.bundles[0].endswith(".bundle"))
        self.assertEqual(run.mode, 0o600)
        self.assertEqual(run.uploaded, run.bundles[0])
        self.assertEqual(self.matching(run, "bundle list-heads"),
                         ["git -C /repos/agent-orchestrator bundle list-heads %s"
                          % run.bundles[0]])
        # no mailable patch ever rewrites the commit that was scanned
        self.assertEqual(self.matching(run, "format-patch"), [])
        self.assertEqual(self.matching(run, "am --3way"), [])

    def test_the_sync_switches_to_origin_main_and_fast_forwards(self):
        run = PushFake()
        self.push(run)
        sync = self.matching(run, "merge --ff-only")[0]
        self.assertTrue(sync.startswith("ssh oracle-worker-1 "))
        self.assertIn("git -C ~/ao-push fetch -q --prune origin", sync)
        self.assertIn("git -C ~/ao-push checkout -q --detach origin/main", sync)
        self.assertIn("git -C ~/ao-push fetch -q /tmp/fleet-push-", sync)
        self.assertIn("merge --ff-only FETCH_HEAD", sync)
        self.assertNotIn("reset --hard", sync)
        self.assertNotIn("--force", sync)

    def test_the_push_is_a_plain_fast_forward_of_main(self):
        run = PushFake()
        out = self.push(run)
        self.assertEqual(self.matching(run, "push origin HEAD:main"),
                         ["ssh oracle-worker-1 git -C ~/ao-push push origin "
                          "HEAD:main"])
        self.assertIn("push: %s -> main on oracle-worker-1" % SHA[:7], out)
        self.assertIn(TREE[:6], out)
        self.assertNotIn("CommandResult", out)

    def test_a_synced_commit_that_differs_is_refused(self):
        run = PushFake(synced_head="f" * 40)
        with self.assertRaises(admin.AdminError) as caught:
            self.push(run)
        self.assertEqual(caught.exception.status, 502)
        self.assertIn("not the scanned one", caught.exception.message)
        self.assertEqual(self.matching(run, "push origin HEAD:main"), [])

    def test_a_synced_tree_that_differs_is_refused(self):
        run = PushFake(synced_tree="f" * 40)
        with self.assertRaises(admin.AdminError) as caught:
            self.push(run)
        self.assertEqual(caught.exception.status, 502)
        self.assertIn("not the scanned one", caught.exception.message)
        self.assertEqual(self.matching(run, "push origin HEAD:main"), [])

    def test_a_failing_sync_stops_before_the_push(self):
        run = PushFake(overrides={
            "merge --ff-only": admin.CommandResult(128, "", "fatal: bad revision")})
        with self.assertRaises(admin.AdminError) as caught:
            self.push(run)
        self.assertEqual(caught.exception.status, 502)
        self.assertIn("exit 128", caught.exception.message)
        self.assertEqual(self.matching(run, "push origin HEAD:main"), [])

    def test_a_failing_push_fails_clearly(self):
        run = PushFake(overrides={
            "push origin HEAD:main": admin.CommandResult(
                1, "", "! [rejected] main -> main")})
        with self.assertRaises(admin.AdminError) as caught:
            self.push(run)
        self.assertEqual(caught.exception.status, 502)
        self.assertIn("rejected", caught.exception.message)

    def test_the_bundle_and_the_staging_file_are_cleaned_up(self):
        run = PushFake()
        self.push(run)
        self.assertTrue(run.staging.startswith("/tmp/fleet-push-"))
        self.assertTrue(run.staging.endswith(".bundle"))
        self.assertFalse(os.path.exists(run.bundles[0]))
        self.assertEqual(self.matching(run, "rm -f " + run.staging),
                         ["ssh oracle-worker-1 rm -f %s" % run.staging])

    def test_a_failed_sync_still_cleans_up_both_sides(self):
        run = PushFake(overrides={
            "merge --ff-only": admin.CommandResult(128, "", "fatal: bad revision")})
        with self.assertRaises(admin.AdminError):
            self.push(run)
        self.assertFalse(os.path.exists(run.bundles[0]))
        self.assertEqual(self.matching(run, "rm -f " + run.staging),
                         ["ssh oracle-worker-1 rm -f %s" % run.staging])

    def test_an_empty_range_is_refused_instead_of_pushed(self):
        run = PushFake(overrides={"rev-list": admin.CommandResult(0, "")})
        with self.assertRaises(admin.AdminDenied) as caught:
            self.push(run)
        self.assertIn("nothing new to push", caught.exception.message)
        self.assertEqual(run.bundles, [])
        self.assertEqual(self.matching(run, "scp"), [])

    def test_an_unresolvable_base_falls_back_to_the_merge_base(self):
        base = "e" * 40
        run = PushFake(overrides={
            "rev-parse --verify": admin.CommandResult(128, "", "fatal: needed"),
            "merge-base": admin.CommandResult(0, base + "\n")})
        out = self.push(run)
        self.assertIn("base: %s" % base, out)
        self.assertEqual(self.matching(run, "rev-list"),
                         ["git -C /repos/agent-orchestrator rev-list %s..HEAD"
                          % base])

    def test_a_base_that_cannot_be_resolved_at_all_fails_cleanly(self):
        run = PushFake(overrides={
            "rev-parse --verify": admin.CommandResult(128, "", "fatal: needed"),
            "merge-base": admin.CommandResult(1, "", "fatal: no merge base")})
        with self.assertRaises(admin.AdminError) as caught:
            self.push(run)
        self.assertEqual(caught.exception.status, 502)
        self.assertIn("cannot resolve the base", caught.exception.message)
        self.assertEqual(run.bundles, [])

    def test_the_configured_base_sha_wins_over_origin_main(self):
        run = PushFake()
        self.push(run, base_sha="c7dfa73")
        self.assertEqual(self.matching(run, "rev-list"),
                         ["git -C /repos/agent-orchestrator rev-list "
                          "c7dfa73..HEAD"])
        self.assertEqual(self.matching(run, "/scan.sh")[-1],
                         "bash /scan.sh /repos/agent-orchestrator c7dfa73")

    def test_new_privacy_hits_block_the_push_and_never_echo_a_line(self):
        run = PushFake(
            scan_head="2 hit(s):\nHEAD:docs/a.md:4:%s\n"
                      "HEAD:docs/a.md:9:%s\n" % (FAKE_AWS_KEY_ID, FAKE_AWS_KEY_ID),
            scan_base="1 hit(s):\nBASE:docs/a.md:4:%s\n" % FAKE_AWS_KEY_ID)
        with self.assertRaises(admin.AdminDenied) as caught:
            self.push(run)
        self.assertIn("1 new hit", caught.exception.message)
        self.assertIn("docs/a.md", caught.exception.message)
        self.assertNotIn(FAKE_AWS_KEY_ID, caught.exception.message)
        # nothing was bundled, copied or pushed
        self.assertEqual(run.bundles, [])
        self.assertEqual(self.matching(run, "scp"), [])

    def test_hits_already_at_the_base_are_not_new(self):
        run = PushFake(
            scan_head="2 hit(s):\nHEAD:a.py:1:x\nHEAD:b.py:1:y\n",
            scan_base="2 hit(s):\nBASE:a.py:1:x\nBASE:b.py:1:y\n")
        out = self.push(run)
        self.assertIn("0 new", out)

    def test_a_commit_by_anybody_else_is_refused(self):
        run = PushFake(name="someone", email="someone@example.com")
        with self.assertRaises(admin.AdminDenied) as caught:
            self.push(run)
        self.assertIn("blackdragoon26", caught.exception.message)

    def test_a_commit_without_the_exact_trailer_is_refused(self):
        for body in ("feat: x",
                     "feat: x\n\nSigned-off-by: Someone <someone@example.com>",
                     "feat: x\n\nsigned-off-by: blackdragoon26"):
            run = PushFake(body=body)
            with self.assertRaises(admin.AdminDenied) as caught:
                self.push(run)
            self.assertIn("Signed-off-by", caught.exception.message)

    def test_a_commit_message_with_attribution_is_refused(self):
        run = PushFake(body="feat: x\n\nGenerated with Claude Code")
        with self.assertRaises(admin.AdminDenied) as caught:
            self.push(run)
        self.assertIn("AI attribution", caught.exception.message)

    def test_a_secret_in_the_diff_is_refused_by_count_and_file_only(self):
        run = PushFake(diff="--- a/x\n+++ b/notes.md\n+key = %s\n"
                            % FAKE_GITHUB_TOKEN)
        with self.assertRaises(admin.AdminDenied) as caught:
            self.push(run)
        self.assertIn("notes.md", caught.exception.message)
        self.assertNotIn(FAKE_GITHUB_TOKEN, caught.exception.message)

    def test_push_without_a_configured_scan_is_refused(self):
        run = PushFake()
        with self.assertRaises(admin.AdminDenied):
            executor(run=run).run_risky("push", {})
        self.assertEqual(run.calls, [])

    def test_a_failing_privacy_scan_binary_is_not_a_clean_one(self):
        run = PushFake(overrides={"scan.sh": admin.CommandResult(
            2, "", "no such file")})
        with self.assertRaises(admin.AdminError) as caught:
            self.push(run)
        self.assertEqual(caught.exception.status, 502)
        self.assertIn("privacy scan", caught.exception.message)


class TestDiffSecretScan(unittest.TestCase):
    """The apply and push scans read ``redact``'s patterns, not a shorter copy.

    A key format the redactor knows must be refused by the diff scan too: an
    ``sk-ant-``, ``sk-proj-``, ``AIza`` or ``ghr_`` token that reached a log as
    ``[REDACTED:...]`` must never reach a pushed commit, and ordinary code that
    merely looks like a prefix must still pass.
    """

    def scan(self, *added):
        diff = "".join("+%s\n" % line for line in added)
        return admin.scan_diff("--- a/notes.md\n+++ b/notes.md\n" + diff)

    def test_the_scan_reads_the_redactors_own_patterns(self):
        self.assertEqual(tuple(admin.SECRET_PATTERNS),
                         tuple(redact.SECRET_PATTERNS))

    def test_every_shape_the_redactor_masks_is_counted_in_a_diff(self):
        for kind, secret in DIFF_SECRETS:
            with self.subTest(kind=kind):
                # the fixture really is a shape the redactor recognizes
                self.assertNotIn(secret, redact.redact("x " + secret + " y"))
                self.assertEqual(self.scan("key = " + secret), (1, ["notes.md"]))

    def test_the_count_and_the_file_names_are_all_that_leave_the_scan(self):
        for kind, secret in DIFF_SECRETS:
            with self.subTest(kind=kind):
                count, names = self.scan("key = " + secret)
                self.assertEqual(count, 1)
                self.assertEqual(names, ["notes.md"])
                self.assertNotIn(secret, repr((count, names)))

    def test_an_unfinished_private_key_header_is_refused(self):
        self.assertEqual(self.scan("key = " + PEM_HEADER), (1, ["notes.md"]))
        # the redactor needs the whole block; the scan refuses the header alone
        self.assertIn(PEM_HEADER, redact.redact(PEM_HEADER))

    def test_a_jwt_header_longer_than_an_hs256_one_is_still_a_finding(self):
        header = LONG_HEADER_JWT.split(".")[0]
        # a header carrying a 'kid' is the ordinary RS256 case: its first
        # segment alone is longer than the HS256 token above, whole
        self.assertGreater(len(header), 80)
        self.assertEqual(self.scan(LONG_HEADER_JWT), (1, ["notes.md"]))
        self.assertNotIn(LONG_HEADER_JWT, redact.redact(LONG_HEADER_JWT))

    def test_token_bodies_shorter_than_thirty_characters_are_still_findings(self):
        for kind, secret in (("github", FAKE_GITHUB_TOKEN),
                             ("openai", SHORT_OPENAI_KEY)):
            with self.subTest(kind=kind):
                # no assignment on the line: only the token's own shape can match
                self.assertEqual(self.scan(secret), (1, ["notes.md"]))
                self.assertNotIn(secret, redact.redact(secret))

    def test_ordinary_code_is_not_a_secret(self):
        diff = "--- a/notes.md\n+++ b/notes.md\n" + "\n".join(DIFF_BENIGN) + "\n"
        self.assertEqual(admin.scan_diff(diff), (0, []))

    def test_only_added_lines_are_scanned(self):
        secret = DIFF_SECRETS[0][1]
        head = "--- a/notes.md\n+++ b/notes.md\n"
        self.assertEqual(admin.scan_diff(head + "-key = %s\n" % secret), (0, []))
        self.assertEqual(admin.scan_diff(head + " key = %s\n" % secret), (0, []))
        self.assertEqual(admin.scan_diff(head + "+key = %s\n" % secret),
                         (1, ["notes.md"]))

    def test_a_secret_after_a_carriage_return_on_an_added_line_is_counted(self):
        secret = DIFF_SECRETS[0][1]
        head = "--- a/notes.md\n+++ b/notes.md\n"
        # splitlines() would cut this at the '\r' and hand the tail over
        # without its '+' -- a line no scan would look at
        self.assertEqual(admin.scan_diff(head + "+first\rkey = %s\n" % secret),
                         (1, ["notes.md"]))
        self.assertEqual(admin.scan_diff("+first\rkey = %s\n" % secret),
                         (1, ["?"]))

    def test_an_added_line_starting_with_two_pluses_is_still_scanned(self):
        secret = DIFF_SECRETS[0][1]
        head = "--- a/notes.md\n+++ b/notes.md\n@@ -1,2 +1,4 @@\n"
        # a file line reading "++ b/other.md": the diff puts a '+' in front of
        # it, so inside the hunk it is "+++ b/other.md" -- content, not a header
        self.assertEqual(admin.scan_diff(head + " context\n+++ b/other.md\n"
                                        "+key = %s\n" % secret),
                         (1, ["notes.md"]))
        # and when the secret itself sits on such a line
        self.assertEqual(admin.scan_diff(head + "+++ key = %s\n+plain\n" % secret),
                         (1, ["notes.md"]))

    def test_a_removal_starting_with_two_dashes_does_not_end_the_hunk(self):
        secret = DIFF_SECRETS[0][1]
        # a removed line reading "-- a stale comment" arrives as "--- a stale
        # comment": it is a removal, so the hunk keeps running and the next
        # line -- a file line reading "++ b/other.md" -- is content too
        diff = ("--- a/notes.md\n+++ b/notes.md\n@@ -1,2 +1,2 @@\n"
                "--- a stale comment\n+++ b/other.md\n+key = %s\n" % secret)
        self.assertEqual(admin.scan_diff(diff), (1, ["notes.md"]))

    def test_a_headerless_diff_still_reads_its_added_lines(self):
        secret = DIFF_SECRETS[0][1]
        self.assertEqual(admin.scan_diff("+++ /dev/null\n+key = %s\n" % secret),
                         (1, ["/dev/null"]))
        # no header at all: the finding is still counted, under no file name
        self.assertEqual(admin.scan_diff("+key = %s\n" % secret), (1, ["?"]))

    def test_an_attribution_line_inside_a_hunk_is_named_by_its_own_file(self):
        diff = ("--- a/notes.md\n+++ b/notes.md\n@@ -1 +1,2 @@\n"
                " context\n+Co-Authored-By: Claude <noreply@anthropic.com>\n")
        self.assertEqual(admin.scan_attribution_lines(diff), ["notes.md"])
        # an added line reading "++ b/other.md" renames nothing: the file that
        # really adds the trailer is still the one that is named
        diff = ("--- a/notes.md\n+++ b/notes.md\n@@ -1,2 +1,3 @@\n"
                " context\n+++ b/other.md\n+Generated with Claude Code\n")
        self.assertEqual(admin.scan_attribution_lines(diff), ["notes.md"])

    def test_apply_refuses_the_shapes_the_scan_used_to_miss(self):
        for kind, secret in self.missed_shapes():
            with self.subTest(kind=kind):
                fixture = ReadyTask(self)
                patch = ("--- a/notes.txt\n+++ b/notes.txt\n+key = %s\n"
                         % secret).encode("utf-8")
                worker = admin.AdminExecutor(ops=fixture.ops(patch=patch),
                                            repo_root=fixture.root)
                with self.assertRaises(admin.AdminDenied) as caught:
                    worker.run_risky("apply", {"task": "t-ready"})
                self.assertIn("secret-shaped", caught.exception.message)
                self.assertIn("notes.txt", caught.exception.message)
                self.assertNotIn(secret, caught.exception.message)
                self.assertEqual(fixture.head(), fixture.base)

    def test_push_refuses_the_shapes_the_scan_used_to_miss(self):
        for kind, secret in self.missed_shapes():
            with self.subTest(kind=kind):
                run = PushFake(diff="--- a/x\n+++ b/notes.md\n+key = %s\n"
                                    % secret)
                with self.assertRaises(admin.AdminDenied) as caught:
                    executor(run=run, privacy_scan="/scan.sh").run_risky(
                        "push", {})
                self.assertIn("notes.md", caught.exception.message)
                self.assertNotIn(secret, caught.exception.message)

    @staticmethod
    def missed_shapes():
        """The shapes the scan used to miss: the issue's four, plus a PEM header."""
        named = ("anthropic", "openai-project", "google-api", "github-refresh")
        shapes = [(kind, secret) for kind, secret in DIFF_SECRETS
                  if kind in named]
        return shapes + [("private-key", PEM_HEADER)]

    def test_a_push_of_ordinary_code_is_not_refused(self):
        run = PushFake(diff="--- a/x\n+++ b/notes.md\n"
                            + "\n".join(DIFF_BENIGN) + "\n")
        out = executor(run=run, privacy_scan="/scan.sh").run_risky("push", {})
        self.assertIn("push: %s -> main" % SHA[:7], out)


class TestPushOnTheCockpitHost(unittest.TestCase):
    """A push whose rendezvous is on the cockpit's own host stays local.

    With ``--cockpit-host oracle-worker-1`` the ``~/ao-push`` rendezvous *is* a
    checkout on this machine: the bundle is already here, so no ``scp`` and no
    ``ssh`` may appear, and the same scanned commit and tree are still verified
    before main is fast-forwarded.
    """

    def setUp(self):
        self.home = temp_home()

    def push(self, run, host=None):
        detail = {} if host is None else {"host": host}
        return executor(run=run, privacy_scan="/scan.sh",
                        local_host="oracle-worker-1",
                        home=self.home).run_risky("push", detail)

    def matching(self, run, marker):
        return [line for line in run.argv() if marker in line]

    def test_the_sync_and_the_push_run_here_with_no_scp_and_no_ssh(self):
        run = PushFake()
        out = self.push(run)
        target = os.path.join(self.home, "ao-push")
        self.assertEqual(self.matching(run, "scp "), [])
        self.assertEqual([line for line in run.argv() if line.startswith("ssh ")],
                         [])
        self.assertEqual(self.matching(run, "git -C %s " % target), [
            "git -C %s fetch -q --prune origin" % target,
            "git -C %s checkout -q --detach origin/main" % target,
            "git -C %s fetch -q %s HEAD" % (target, run.bundles[0]),
            "git -C %s merge --ff-only FETCH_HEAD" % target,
            "git -C %s rev-parse HEAD" % target,
            "git -C %s rev-parse HEAD^{tree}" % target,
            "git -C %s push origin HEAD:main" % target,
        ])
        self.assertIn("push: %s -> main on oracle-worker-1" % SHA[:7], out)
        self.assertIn(TREE[:6], out)
        self.assertIn("privacy scan: clean", out)

    def test_the_bundle_is_still_the_transfer_and_it_is_removed(self):
        run = PushFake()
        self.push(run)
        self.assertTrue(run.bundles[0].endswith(".bundle"))
        self.assertFalse(os.path.exists(run.bundles[0]))
        # nothing was staged on another machine, so nothing is cleaned there
        self.assertIsNone(run.staging)

    def test_a_synced_tree_that_differs_is_still_refused(self):
        target = os.path.join(self.home, "ao-push")

        class WrongTree(PushFake):
            """The rendezvous answers a tree that is not the scanned one."""

            def __call__(inner, argv, timeout=None):
                if ("rev-parse" in argv and target in argv
                        and any(arg.endswith("^{tree}") for arg in argv)):
                    inner.calls.append(list(argv))
                    return admin.CommandResult(0, "f" * 40 + "\n")
                return PushFake.__call__(inner, argv, timeout)

        run = WrongTree()
        with self.assertRaises(admin.AdminError) as caught:
            self.push(run)
        self.assertEqual(caught.exception.status, 502)
        self.assertIn("not the scanned one", caught.exception.message)
        self.assertEqual(self.matching(run, "push origin HEAD:main"), [])

    def test_a_commit_without_the_sign_off_is_refused_here_too(self):
        run = PushFake(body="chore: one\n")
        with self.assertRaises(admin.AdminDenied) as caught:
            self.push(run)
        self.assertIn("Signed-off-by", caught.exception.message)
        self.assertEqual(self.matching(run, "push origin HEAD:main"), [])

    def test_another_host_is_still_reached_over_ssh(self):
        run = PushFake()
        self.push(run, host="vivobook")
        self.assertEqual(self.matching(run, "scp -q "),
                         ["scp -q %s vivobook:%s" % (run.uploaded, run.staging)])
        self.assertTrue(self.matching(run, "ssh vivobook git -C ~/ao-push push "
                                           "origin HEAD:main"))


class TestPushRebase(unittest.TestCase):
    """A push over an advanced ``origin/main``: rebase, rerun, then push.

    Only the repository *directory* is real: the affected tests are mapped in
    a temp checkout holding the names the mapping may answer, so ``acceptance/``
    can be present and still never run.
    """

    def setUp(self):
        self.home = temp_home()
        self.root = tempfile.mkdtemp(prefix="admin-rebase-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.repo = os.path.join(self.root, admin.PUSH_REPO)
        os.makedirs(os.path.join(self.repo, "acceptance"))
        for name in ("test_fleet_tui.py", "test_cockpit_admin.py",
                     "test_cockpit_server.py", os.path.join("acceptance",
                                                            "test_local.py")):
            with open(os.path.join(self.repo, name), "w", encoding="utf-8") as handle:
                handle.write("# a test file the mapping may or may not run\n")

    def push(self, run, tests=None):
        self.tests = tests if tests is not None else FakeTests()
        return executor(run=run, privacy_scan="/scan.sh", repo_root=self.root,
                        home=self.home,
                        test_runner=self.tests).run_risky("push", {})

    def matching(self, run, marker):
        return [line for line in run.argv() if marker in line]

    def test_the_push_rebases_our_commits_then_fast_forwards_main(self):
        run = RebaseFake(files=["fleet_tui.py", "test_cockpit_admin.py",
                                "deploy/worker1/fleet-cockpit.service"])
        out = self.push(run)
        self.assertEqual(self.matching(run, "fetch -q origin"),
                         ["git -C %s fetch -q origin" % self.repo])
        # origin/main was proven not to be an ancestor before anything moved
        self.assertEqual(self.matching(run, "merge-base --is-ancestor"),
                         ["git -C %s merge-base --is-ancestor origin/main HEAD"
                          % self.repo])
        self.assertEqual(self.matching(run, "status --porcelain"),
                         ["git -C %s status --porcelain" % self.repo])
        # our own unpushed commits, replayed with the human's own identity so
        # the author, the committer and the Signed-off-by trailer all survive
        self.assertEqual(run.rebases, [
            "git -C %s -c user.name=%s -c user.email=%s rebase origin/main"
            % (self.repo, admin.COMMIT_NAME, admin.COMMIT_EMAIL)])
        self.assertEqual(run.aborts, [])
        self.assertIn("user.name=" + admin.COMMIT_NAME, run.rebases[0])
        self.assertIn("user.email=" + admin.COMMIT_EMAIL, run.rebases[0])
        # only the affected tests, and before a byte was pushed
        self.assertEqual(self.tests.calls, [(
            self.repo, ["test_cockpit_admin.py", "test_cockpit_server.py",
                        "test_fleet_tui.py"])])
        self.assertIn("rebase: 1 own commit(s) replayed onto origin/main", out)
        self.assertIn("affected tests: 3 passed", out)
        self.assertIn("base: origin/main", out)
        self.assertIn("push: %s -> main on oracle-worker-1" % run.rebased[:7], out)
        # the push itself is still a plain fast forward of main
        self.assertEqual(self.matching(run, "push origin HEAD:main"),
                         ["ssh oracle-worker-1 git -C ~/ao-push push origin "
                          "HEAD:main"])
        self.assertEqual([line for line in run.argv() if "--force" in line], [])
        self.assertEqual([line for line in run.argv() if "reset --hard" in line], [])
        # and the transfer is the rebased commit, not the one it replaced
        self.assertEqual(self.matching(run, "bundle create"),
                         ["git -C %s bundle create %s origin/main..HEAD"
                          % (self.repo, run.bundles[0])])
        self.assertEqual(self.matching(run, "bundle list-heads"),
                         ["git -C %s bundle list-heads %s"
                          % (self.repo, run.bundles[0])])

    def test_a_conflicted_rebase_aborts_cleanly_and_pushes_nothing(self):
        run = RebaseFake(conflict=True, conflicted=["notes.txt", "fleet_tui.py"])
        with self.assertRaises(admin.AdminError) as caught:
            self.push(run)
        self.assertIn("notes.txt", caught.exception.message)
        self.assertIn("fleet_tui.py", caught.exception.message)
        self.assertIn("origin/main", caught.exception.message)
        # the checkout is put back on its own commits, at once
        self.assertEqual(run.aborts, ["git -C %s rebase --abort" % self.repo])
        self.assertEqual(self.matching(run, "push origin HEAD:main"), [])
        self.assertEqual(run.bundles, [])
        self.assertEqual(self.tests.calls, [])

    def test_uncommitted_work_stops_the_rebase_before_it_starts(self):
        run = RebaseFake(dirty=True)
        with self.assertRaises(admin.AdminError) as caught:
            self.push(run)
        self.assertEqual(caught.exception.status, 409)
        self.assertIn("uncommitted changes", caught.exception.message)
        self.assertEqual(run.rebases, [])
        self.assertEqual(self.matching(run, "push origin HEAD:main"), [])

    def test_a_commit_without_the_trailer_is_refused_before_the_rebase(self):
        run = RebaseFake(body="chore: one\n")
        with self.assertRaises(admin.AdminDenied) as caught:
            self.push(run)
        self.assertIn("Signed-off-by", caught.exception.message)
        self.assertEqual(run.rebases, [])
        self.assertEqual(run.bundles, [])

    def test_a_failed_affected_test_stops_the_push(self):
        run = RebaseFake()
        with self.assertRaises(admin.AdminError) as caught:
            self.push(run, tests=FakeTests(ok=False))
        self.assertEqual(caught.exception.status, 502)
        self.assertIn("affected tests failed", caught.exception.message)
        self.assertIn("back on its old commits", caught.exception.message)
        self.assertIn("FAILED", caught.exception.message)
        # the checkout is put back on its pre-rebase commit without --hard,
        # nothing was bundled, nothing was pushed
        self.assertEqual(run.aborts, [])
        self.assertEqual(run.resets, [
            "git -C %s reset --keep %s" % (self.repo, run.HEAD_BEFORE)])
        self.assertFalse(run.rebased_now)
        self.assertEqual([line for line in run.argv() if "reset --hard" in line], [])
        self.assertEqual(run.bundles, [])
        self.assertEqual(self.matching(run, "push origin HEAD:main"), [])
        self.assertEqual(self.matching(run, "scp"), [])

    def test_a_second_push_after_failed_affected_tests_still_runs_the_tests(self):
        run = RebaseFake(files=["fleet_tui.py"])
        first_tests = FakeTests(ok=False)
        with self.assertRaises(admin.AdminError):
            self.push(run, tests=first_tests)
        self.assertEqual(first_tests.calls, [(self.repo, ["test_fleet_tui.py"])])
        self.assertFalse(run.rebased_now)
        # Retrying the push must still see origin/main as diverged, rebase
        # again, rerun the affected tests, and refuse to push broken code.
        second_tests = FakeTests(ok=False)
        with self.assertRaises(admin.AdminError) as caught:
            self.push(run, tests=second_tests)
        self.assertEqual(caught.exception.status, 502)
        self.assertEqual(second_tests.calls, [(self.repo, ["test_fleet_tui.py"])])
        self.assertEqual(len(run.rebases), 2)
        self.assertEqual(len(run.resets), 2)
        self.assertFalse(run.rebased_now)
        self.assertEqual(self.matching(run, "push origin HEAD:main"), [])
        # Once the tests pass, the next push rebases, runs them, and lands.
        third_tests = FakeTests(ok=True)
        out = self.push(run, tests=third_tests)
        self.assertEqual(third_tests.calls, [(self.repo, ["test_fleet_tui.py"])])
        self.assertIn("push: %s -> main on oracle-worker-1" % run.rebased[:7], out)

    def test_real_git_failed_affected_tests_restores_old_commit_and_reruns_on_second_push(self):
        tmp = tempfile.mkdtemp(prefix="admin-real-rebase-")
        self.addCleanup(shutil.rmtree, tmp, True)
        origin = os.path.join(tmp, "origin.git")
        work = os.path.join(tmp, admin.PUSH_REPO)
        other = os.path.join(tmp, "other")
        git_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        git_env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")

        def run_git(cwd, *args):
            proc = subprocess.run(
                ["git", "-C", cwd,
                 "-c", "user.name=" + admin.COMMIT_NAME,
                 "-c", "user.email=" + admin.COMMIT_EMAIL,
                 *args],
                env=git_env, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            return proc.stdout.strip()

        os.makedirs(origin)
        run_git(origin, "init", "--bare", "-q", "-b", "main")
        run_git(tmp, "clone", "-q", origin, work)
        with open(os.path.join(work, "fleet_tui.py"), "w", encoding="utf-8") as fh:
            fh.write("# base\n")
        with open(os.path.join(work, "test_fleet_tui.py"), "w", encoding="utf-8") as fh:
            fh.write("# test\n")
        with open(os.path.join(work, "upstream.txt"), "w", encoding="utf-8") as fh:
            fh.write("v1\n")
        run_git(work, "add", "-A")
        run_git(work, "commit", "-q", "-s", "-m", "chore: seed")
        run_git(work, "push", "-q", "origin", "main")
        # Advance origin/main from another clone.
        run_git(tmp, "clone", "-q", origin, other)
        with open(os.path.join(other, "upstream.txt"), "w", encoding="utf-8") as fh:
            fh.write("v2\n")
        run_git(other, "add", "upstream.txt")
        run_git(other, "commit", "-q", "-s", "-m", "chore: upstream change")
        run_git(other, "push", "-q", "origin", "main")
        # Make an unpushed local commit on main in work.
        with open(os.path.join(work, "fleet_tui.py"), "w", encoding="utf-8") as fh:
            fh.write("# local change\n")
        run_git(work, "add", "fleet_tui.py")
        run_git(work, "commit", "-q", "-s", "-m", "fix: local change")
        old_head = run_git(work, "rev-parse", "HEAD")

        def local_runner(argv, timeout=None):
            proc = subprocess.run(argv, env=git_env, capture_output=True, text=True)
            return admin.CommandResult(proc.returncode, proc.stdout, proc.stderr)

        first_tests = FakeTests(ok=False)
        ex = executor(run=local_runner, privacy_scan="/scan.sh",
                      repo_root=tmp, home=self.home, test_runner=first_tests)
        with self.assertRaises(admin.AdminError) as caught:
            ex.run_risky("push", {})
        self.assertEqual(caught.exception.status, 502)
        self.assertEqual(first_tests.calls, [(work, ["test_fleet_tui.py"])])
        # Checkout is back on the pre-rebase commit with a clean tree.
        self.assertEqual(run_git(work, "rev-parse", "HEAD"), old_head)
        self.assertEqual(run_git(work, "status", "--porcelain"), "")
        with open(os.path.join(work, "upstream.txt"), "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "v1\n")

        # Second push still sees divergence, rebases, and reruns the tests.
        second_tests = FakeTests(ok=False)
        ex2 = executor(run=local_runner, privacy_scan="/scan.sh",
                       repo_root=tmp, home=self.home, test_runner=second_tests)
        with self.assertRaises(admin.AdminError):
            ex2.run_risky("push", {})
        self.assertEqual(second_tests.calls, [(work, ["test_fleet_tui.py"])])
        self.assertEqual(run_git(work, "rev-parse", "HEAD"), old_head)

    def test_nothing_is_rebased_when_origin_main_is_already_an_ancestor(self):
        run = PushFake()
        out = self.push(run)
        self.assertEqual([line for line in run.argv() if " rebase " in line], [])
        self.assertEqual(self.tests.calls, [])
        self.assertNotIn("rebase:", out)
        self.assertIn("push: %s -> main on oracle-worker-1" % SHA[:7], out)


class TestAffectedTests(unittest.TestCase):
    """Which repo-root tests a rebased range makes relevant."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="admin-affected-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.repo = os.path.join(self.root, admin.PUSH_REPO)
        os.makedirs(os.path.join(self.repo, "acceptance"))
        for name in ("test_fleet_tui.py", "test_fleet_tui_cache.py",
                     "test_cockpit_admin.py", "test_cockpit_server.py",
                     "test_fleet.py", "notes.md", "acceptance/test_local.py"):
            path = os.path.join(self.repo, name)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("")

    def affected(self, changed):
        return executor(repo_root=self.root,
                        home=self.root)._affected_tests(self.repo, changed)

    def test_a_changed_module_maps_to_the_tests_named_after_it(self):
        self.assertEqual(self.affected(["fleet_tui.py"]),
                         ["test_fleet_tui.py", "test_fleet_tui_cache.py"])
        # the fleet's own prefix is optional in the test file's name
        self.assertEqual(self.affected(["fleet_cockpit_admin.py"]),
                         ["test_cockpit_admin.py"])
        self.assertEqual(self.affected(["notes.md"]), [])

    def test_the_shipped_worker_one_units_are_read_by_the_cockpit_test(self):
        for unit in ("deploy/worker1/fleet-cockpit.service",
                     "deploy/worker1/fleet-runner.service"):
            self.assertEqual(self.affected([unit]), ["test_cockpit_server.py"])

    def test_a_changed_test_file_is_its_own_test(self):
        self.assertEqual(self.affected(["test_cockpit_admin.py"]),
                         ["test_cockpit_admin.py"])

    def test_acceptance_tests_are_never_run_from_here(self):
        self.assertEqual(self.affected(["acceptance/test_local.py"]), [])
        self.assertEqual(self.affected(["acceptance/new_test.py"]), [])

    def test_the_answer_is_a_sorted_unique_list(self):
        got = self.affected(["test_fleet.py", "fleet_tui.py", "fleet_tui.py"])
        self.assertEqual(got, ["test_fleet.py", "test_fleet_tui.py",
                               "test_fleet_tui_cache.py"])


class TestTestTimeout(unittest.TestCase):
    """A post-rebase test rerun gets its own, much longer budget.

    ``self.timeout`` (600s) is sized for one git or ssh command; a rerun over
    every test file a rebase made relevant is a whole suite, so it is given
    ``TEST_TIMEOUT`` (1800s, the headroom CI gives it) instead. A rerun killed
    at ten minutes would fail a push that was in fact sound.
    """

    def test_the_module_constant_matches_ci_headroom(self):
        self.assertEqual(admin.TEST_TIMEOUT, 1800.0)

    def test_the_executor_keeps_the_command_timeout_and_its_own_test_budget(self):
        ex = executor()
        self.assertEqual(ex.timeout, 600.0)
        self.assertEqual(ex.test_timeout, 1800.0)
        self.assertEqual(executor(test_timeout=90.0).test_timeout, 90.0)
        # the ordinary command budget is untouched by the new default
        self.assertEqual(executor(test_timeout=90.0).timeout, 600.0)

    def test_run_affected_tests_uses_the_test_budget(self):
        seen = []

        def test_runner(repo, tests, timeout=None):
            seen.append((repo, list(tests), timeout))
            return admin.CommandResult(0, "1 passed")

        ex = executor(test_runner=test_runner)
        ex._run_affected_tests("/repos/x", ["test_a.py"])
        self.assertEqual(seen, [("/repos/x", ["test_a.py"], 1800.0)])
        ex._run_affected_tests("/repos/x", ["test_a.py"], timeout=42.0)
        self.assertEqual(seen[-1][2], 42.0)
        # an explicit budget of the executor's own is still the caller's call
        self.assertEqual(seen[0][2] != ex.timeout, True)

    def test_run_tests_hands_pytest_the_test_budget_not_the_command_timeout(self):
        original = admin.subprocess.run
        seen = []

        def recorder(argv, **kwargs):
            seen.append(kwargs.get("timeout"))
            return SimpleNamespace(returncode=0, stdout="1 passed", stderr="")

        admin.subprocess.run = recorder
        self.addCleanup(setattr, admin.subprocess, "run", original)
        ex = executor()
        self.assertEqual(ex.run_tests("/repos/x", ["test_a.py"]).returncode, 0)
        self.assertEqual(seen, [1800.0])
        ex.run_tests("/repos/x", ["test_a.py"], timeout=45.0)
        self.assertEqual(seen[-1], 45.0)


class TestRebasePolicy(unittest.TestCase):
    """``rebase`` is risky, and auto-approved for agent-orchestrator only."""

    BOSS = {"pinned": True, "project": admin.PUSH_REPO, "id": "conv-boss"}
    OTHER = {"pinned": True, "project": "bpfilter", "id": "conv-other"}
    UNPINNED = {"pinned": False, "project": admin.PUSH_REPO, "id": "conv-chat"}

    def test_rebase_is_a_risky_action(self):
        self.assertIn("rebase", admin.RISKY_ACTIONS)
        self.assertIn("rebase", admin.AUTO_APPROVE_ACTIONS)
        kind, detail = admin.check_action("rebase", {})
        self.assertEqual(kind, "risky")
        self.assertEqual(detail, {})

    def test_rebase_is_refused_for_every_other_repository(self):
        for name in ("bpfilter", "hami", "Myprod", "myprod", "fleet-run"):
            with self.assertRaises(admin.AdminError) as caught:
                admin.check_action("rebase", {"repo": name})
            self.assertEqual(caught.exception.status, 403)
        self.assertEqual(admin.check_action(
            "rebase", {"repo": admin.PUSH_REPO})[0], "risky")

    def test_rebase_takes_an_optional_well_formed_sha(self):
        self.assertEqual(admin.check_action("rebase", {"sha": SHA})[0], "risky")
        self.assertEqual(admin.check_action("rebase", {"sha": SHA[:7]})[0],
                         "risky")
        for bad in ("HEAD", "not-a-sha", SHA + "0"):
            with self.assertRaises(admin.AdminError) as caught:
                admin.check_action("rebase", {"sha": bad})
            self.assertEqual(caught.exception.status, 400)

    def test_rebase_takes_an_optional_well_formed_base(self):
        # --base names the HEAD a resolution was resolved against, so a stale
        # one can be refused: it is optional, and a sha when given.
        self.assertEqual(admin.check_action("rebase", {"base": SHA})[0], "risky")
        self.assertEqual(
            admin.check_action("rebase", {"sha": SHA, "base": SHA})[0], "risky")
        for bad in ("HEAD", "origin/main", "not-a-sha", SHA + "0"):
            with self.assertRaises(admin.AdminError) as caught:
                admin.check_action("rebase", {"base": bad})
            self.assertEqual(caught.exception.status, 400)

    def test_rebase_refuses_unexpected_fields_and_other_branches(self):
        with self.assertRaises(admin.AdminError) as caught:
            admin.check_action("rebase", {"force": "yes"})
        self.assertEqual(caught.exception.status, 400)
        with self.assertRaises(admin.AdminDenied):
            admin.check_action("rebase", {"branch": "dev"})

    def test_rebase_is_auto_approved_only_in_the_pinned_boss_conversation(self):
        self.assertTrue(admin.is_auto_approved("rebase", {},
                                              conversation=self.BOSS))
        self.assertTrue(admin.is_auto_approved(
            "rebase", {"repo": admin.PUSH_REPO, "sha": SHA},
            conversation=self.BOSS))
        self.assertFalse(admin.is_auto_approved("rebase", {},
                                               conversation=self.UNPINNED))
        self.assertFalse(admin.is_auto_approved("rebase", {},
                                               conversation=self.OTHER))
        self.assertFalse(admin.is_auto_approved(
            "rebase", {"repo": "hami"}, conversation=self.BOSS))
        self.assertFalse(admin.is_auto_approved(
            "rebase", {"branch": "dev"}, conversation=self.BOSS))

    def test_the_card_still_describes_a_rebase_in_plain_words(self):
        self.assertIn("origin/main", admin.plain_summary("rebase", {}))
        self.assertIn(SHA[:7], admin.plain_summary("rebase", {"sha": SHA}))


def rebase_git_env(cwd):
    """The environment a real temp repository is driven in: no user config,
    no inherited ``GIT_*`` wiring, no credential prompt."""
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("GIT_", "FLEET_ADMIN_"))}
    env.update(HOME=cwd, GIT_CONFIG_GLOBAL=os.devnull,
               GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    return env


class _RebaseFixture:
    """A real bare origin and a real ``agent-orchestrator`` checkout.

    Only the directory the executor resolves is real: ``repo_root`` names the
    temp root, so the checkout it works in is ``<root>/agent-orchestrator``. The
    commands themselves really run (git, not a fake), which is what proves the
    abort, the fast-forward and the ``reset --keep`` land where they say.
    """

    def build(self, test):
        self.test = test
        self.root = tempfile.mkdtemp(prefix="admin-rebase-action-")
        test.addCleanup(shutil.rmtree, self.root, True)
        self.home = temp_home()
        self.origin = os.path.join(self.root, "origin.git")
        self.work = os.path.join(self.root, admin.PUSH_REPO)
        os.makedirs(self.origin)
        self.git(self.origin, "init", "--bare", "-q", "-b", "main")
        self.git(self.root, "clone", "-q", self.origin, self.work)
        self.write(self.work, "app.py", "v1\n")
        self.write(self.work, "notes.txt", "n1\n")
        self.commit(self.work, "chore: seed")
        # a clone of an empty origin tracks nothing: publish the seed and fetch
        # it, so ``origin/main`` is the ref the action reads
        self.git(self.work, "push", "-q", "origin", "main")
        self.fetch()

    # -- building the repository ------------------------------------------

    def git(self, cwd, *args):
        proc = subprocess.run(["git", "-C", cwd] + list(args),
                              env=rebase_git_env(cwd), capture_output=True,
                              text=True)
        self.test.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        return proc.stdout

    def rev(self, repo, ref="HEAD"):
        return self.git(repo, "rev-parse", ref).strip()

    def write(self, repo, name, body):
        path = os.path.join(repo, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(body)

    def read(self, repo, name):
        with open(os.path.join(repo, name), "r", encoding="utf-8") as handle:
            return handle.read()

    def commit(self, repo, message, signoff=True):
        self.git(repo, "add", "-A")
        args = ["-c", "user.name=" + admin.COMMIT_NAME,
                "-c", "user.email=" + admin.COMMIT_EMAIL, "commit", "-q"]
        if signoff:
            args.append("-s")
        args += ["-m", message]
        self.git(repo, *args)
        return self.rev(repo)

    def commit_file(self, repo, name, body, message, signoff=True):
        self.write(repo, name, body)
        return self.commit(repo, message, signoff=signoff)

    def advance_origin(self, name="notes.txt", body="n2\n"):
        """One commit pushed to ``origin/main`` from another clone."""
        other = os.path.join(self.root, "upstream-work")
        if os.path.isdir(other):
            self.git(other, "pull", "-q", "origin", "main")
        else:
            self.git(self.root, "clone", "-q", self.origin, other)
        sha = self.commit_file(other, name, body, "chore: upstream change")
        self.git(other, "push", "-q", "origin", "main")
        return sha

    def cherry_pick_upstream(self, *shas):
        """Put ``shas``' patches on ``origin/main`` as commits of their own.

        Cherry-picking rewrites the sha and keeps the patch, which is exactly
        how a commit lands upstream already applied -- by a cherry-pick or a
        rebase-merge -- while this checkout still holds the original.
        """
        other = os.path.join(self.root, "upstream-work")
        if os.path.isdir(other):
            self.git(other, "pull", "-q", "origin", "main")
        else:
            self.git(self.root, "clone", "-q", self.origin, other)
        # the commits are unpushed here, so the upstream clone must be handed
        # them explicitly before it can pick them
        self.git(other, "fetch", "-q", self.work)
        picked = []
        for sha in shas:
            self.git(other, "-c", "user.name=" + admin.COMMIT_NAME,
                     "-c", "user.email=" + admin.COMMIT_EMAIL,
                     "cherry-pick", sha)
            # The same patch, dated unmistakably differently: a cherry-pick in
            # the same second as the local commit would otherwise reproduce it
            # commit for commit, and there would be no divergence to test.
            self.git(other, "-c", "user.name=" + admin.COMMIT_NAME,
                     "-c", "user.email=" + admin.COMMIT_EMAIL,
                     "commit", "--amend", "--no-edit",
                     "--date=2001-01-01T00:00:00")
            picked.append(self.rev(other))
        self.git(other, "push", "-q", "origin", "main")
        return picked[0] if len(picked) == 1 else picked

    def fetch(self):
        self.git(self.work, "fetch", "-q", "origin")

    def merge_base(self):
        return self.git(self.work, "merge-base", "origin/main", "HEAD").strip()

    # -- driving the action ----------------------------------------------

    def runner(self, calls=None):
        """A real command runner that also records the argv it ran."""
        env = rebase_git_env(self.root)

        def run(argv, timeout=None):
            if calls is not None:
                calls.append(" ".join(argv))
            proc = subprocess.run(list(argv), env=env, capture_output=True,
                                  text=True)
            return admin.CommandResult(proc.returncode, proc.stdout,
                                       proc.stderr)

        return run

    def rebase(self, calls=None, detail=None, **kwargs):
        ex = executor(run=self.runner(calls), repo_root=self.root,
                      home=self.home, **kwargs)
        return ex.run_risky("rebase", detail or {})


class TestRebaseAction(_RebaseFixture, unittest.TestCase):
    """``fleet-admin rebase`` on a real checkout: three answers, no force."""

    def setUp(self):
        self.build(self)

    def test_an_up_to_date_checkout_moves_nothing(self):
        head = self.rev(self.work)
        calls = []
        self.fetch()
        out = self.rebase(calls)
        self.assertEqual(
            out, "rebase: already up to date with origin/main (%s)" % head[:7])
        self.assertEqual(self.rev(self.work), head)
        self.assertEqual(self.rev(self.work, "origin/main"), head)
        # origin was still fetched, and nothing was replayed or merged
        self.assertIn("git -C %s fetch -q --prune origin" % self.work, calls)
        self.assertEqual([line for line in calls
                          if " rebase origin/main" in line
                          or "merge --ff-only" in line], [])
        self.assertEqual(self.git(self.work, "status", "--porcelain").strip(),
                         "")

    def test_a_checkout_behind_origin_main_is_fast_forwarded(self):
        head = self.rev(self.work)
        upstream = self.advance_origin()
        out = self.rebase()
        new_head = self.rev(self.work)
        self.assertNotEqual(new_head, head)
        self.assertEqual(new_head, upstream)
        self.assertEqual(self.rev(self.work, "origin/main"), upstream)
        self.assertEqual(out, "rebase: fast-forwarded main to origin/main (%s)"
                         % new_head[:7])
        # a fast-forward, not a merge commit and not a replay
        self.assertEqual(self.git(self.work, "rev-list", "--count",
                                  "HEAD").strip(), "2")
        self.assertEqual(self.read(self.work, "notes.txt"), "n2\n")
        self.assertEqual(self.git(self.work, "status", "--porcelain").strip(),
                         "")

    def test_a_diverged_checkout_keeps_its_rebased_commit(self):
        ours = self.commit_file(self.work, "app.py", "local v2\n",
                                "fix: local change")
        upstream = self.advance_origin()
        calls = []
        out = self.rebase(calls)
        head = self.rev(self.work)
        self.assertNotEqual(head, ours)
        self.assertEqual(out, "rebase: 1 own commit(s) replayed onto "
                              "origin/main, now %s" % head[:7])
        # kept: the checkout is on the replayed commit, whose parent is the
        # upstream commit -- not rolled back, not a merge commit
        self.assertEqual(self.rev(self.work, "HEAD^"), upstream)
        self.assertEqual(self.read(self.work, "app.py"), "local v2\n")
        self.assertEqual(self.read(self.work, "notes.txt"), "n2\n")
        self.assertEqual(self.git(self.work, "status", "--porcelain").strip(),
                         "")
        # the human's own identity and the Signed-off-by trailer survive
        meta = self.git(self.work, "show", "-s",
                        "--format=%an%x00%ae%x00%cn%x00%ce%x00%B", "HEAD")
        fields = meta.split("\x00", 4)
        self.assertEqual((fields[0], fields[1]),
                         (admin.COMMIT_NAME, admin.COMMIT_EMAIL))
        self.assertEqual((fields[2], fields[3]),
                         (admin.COMMIT_NAME, admin.COMMIT_EMAIL))
        self.assertIn(admin.SIGN_OFF,
                      [line.strip() for line in fields[4].splitlines()])
        # the replay used the human's identity, and nothing was forced
        self.assertIn("git -C %s -c user.name=%s -c user.email=%s rebase "
                      "origin/main"
                      % (self.work, admin.COMMIT_NAME, admin.COMMIT_EMAIL),
                      calls)
        self.assertEqual([line for line in calls
                          if "--force" in line or "reset" in line], [])
        self.assertEqual(self.merge_base(), upstream)

    def test_a_real_conflict_aborts_cleanly_and_names_what_clashed(self):
        old_head = self.commit_file(self.work, "app.py", "local v2\n",
                                    "fix: local change")
        upstream = self.advance_origin("app.py", "upstream v2\n")
        self.fetch()
        base = self.merge_base()
        calls = []
        with self.assertRaises(admin.AdminError) as caught:
            self.rebase(calls)
        error = caught.exception
        self.assertEqual(error.status, 409)
        # everything the boss needs to resolve it elsewhere is in the message
        self.assertIn("app.py", error.message)
        self.assertIn(upstream[:7], error.message)
        self.assertIn(old_head[:7], error.message)
        self.assertIn(base[:7], error.message)
        # including the HEAD to name as --base when the resolution is landed,
        # since any unpushed commit after it would otherwise be dropped
        self.assertIn("--base %s" % old_head[:7], error.message)
        # the rebase was aborted at once: no checkout left mid-rebase
        self.assertIn("git -C %s rebase --abort" % self.work, calls)
        self.assertFalse(os.path.exists(os.path.join(self.work, ".git",
                                                     "rebase-merge")))
        self.assertFalse(os.path.exists(os.path.join(self.work, ".git",
                                                     "rebase-apply")))
        # and the checkout is exactly where it was
        self.assertEqual(self.rev(self.work), old_head)
        self.assertEqual(self.read(self.work, "app.py"), "local v2\n")
        self.assertEqual(self.git(self.work, "status", "--porcelain").strip(),
                         "")
        self.assertEqual([line for line in calls
                          if "merge --ff-only" in line
                          or "--force" in line], [])

    def test_published_history_is_never_rewritten_by_the_replay(self):
        before = self.rev(self.work, "origin/main")
        self.commit_file(self.work, "app.py", "local v2\n", "fix: local change")
        upstream = self.advance_origin()
        self.rebase()
        # origin/main is an ancestor of the rebased HEAD, unchanged on the
        # remote and in the ref this checkout holds
        self.assertEqual(self.rev(self.work, "origin/main"), upstream)
        self.assertNotEqual(before, upstream)
        self.assertEqual(self.git(self.work, "merge-base", "origin/main",
                                  "HEAD").strip(), upstream)

    def test_a_replayed_commit_keeps_the_writers_that_wrote_it(self):
        store = admin.CodeReviewStore(os.path.join(self.root, "reviews.json"))
        ours = self.commit_file(self.work, "app.py", "local v2\n",
                                "fix: local change")
        store.record_writer(tree=self.rev(self.work, "%s^{tree}" % ours),
                            writer="vibe/mistral-large-4-0", commit=ours)
        upstream = self.advance_origin()
        self.rebase(review_store=store)
        head = self.rev(self.work)
        self.assertNotEqual(head, ours)
        # The replay gave the commit a new sha (and a new tree), so the writer
        # that wrote it must travel with it: the review of the replayed range
        # would otherwise see no known writers and let that very model approve
        # its own code.
        ex = executor(run=self.runner(), repo_root=self.root, home=self.home,
                      review_store=store, require_review=True,
                      commit_reviewer=lambda **kwargs: {
                          "verdict": "pass", "reason": "",
                          "reviewer": "vibe/mistral-large-4-0"})
        self.assertIn("vibe/mistral-large-4-0",
                      ex._collect_range_writers(self.work, upstream, head))
        with self.assertRaises(admin.AdminDenied) as caught:
            ex._require_reviewed_range(self.work, "origin/main", head,
                                       allow_auto_review=True)
        self.assertIn("same model family", caught.exception.message)

    def test_a_commit_already_upstream_as_a_cherry_pick_leaves_the_checkout_up_to_date(self):
        ours = self.commit_file(self.work, "app.py", "local v2\n",
                                "fix: local change")
        upstream = self.cherry_pick_upstream(ours)
        self.fetch()
        calls = []
        out = self.rebase(calls)
        head = self.rev(self.work)
        # the replay dropped our commit because its patch is already upstream:
        # the checkout is on origin/main, which is the whole point
        self.assertNotEqual(head, ours)
        self.assertEqual(head, upstream)
        self.assertEqual(head, self.rev(self.work, "origin/main"))
        self.assertEqual(self.git(self.work, "rev-list",
                                  "origin/main..HEAD").strip(), "")
        self.assertEqual(out, "rebase: already up to date with origin/main "
                              "(%s; local commits were already upstream)"
                         % head[:7])
        # not refused, and not rolled back onto the old diverged commit
        self.assertEqual([line for line in calls
                          if "reset" in line or "--force" in line], [])
        self.assertEqual(self.read(self.work, "app.py"), "local v2\n")
        self.assertEqual(self.git(self.work, "status", "--porcelain").strip(),
                         "")

    def test_only_the_commits_that_were_not_upstream_yet_are_reported(self):
        store = admin.CodeReviewStore(os.path.join(self.root, "reviews.json"))
        already = self.commit_file(self.work, "app.py", "local v2\n",
                                   "fix: local change")
        kept = self.commit_file(self.work, "extra.py", "helper\n",
                                "feat: new helper")
        # the model that wrote the commit that survives the replay
        store.record_writer(tree=self.rev(self.work, "%s^{tree}" % kept),
                            writer="vibe/mistral-large-4-0", commit=kept)
        upstream = self.cherry_pick_upstream(already)
        self.fetch()
        out = self.rebase(review_store=store)
        head = self.rev(self.work)
        self.assertNotEqual(head, kept)
        # one of the two was already upstream, so exactly one was replayed
        self.assertEqual(out, "rebase: 1 own commit(s) replayed onto "
                              "origin/main, now %s" % head[:7])
        self.assertNotIn("2 own commit(s)", out)
        # and it is the genuinely new one, on top of origin/main
        self.assertEqual(self.rev(self.work, "HEAD^"), upstream)
        self.assertEqual(self.git(self.work, "rev-list", "--count",
                                  "origin/main..HEAD").strip(), "1")
        self.assertEqual(self.read(self.work, "app.py"), "local v2\n")
        self.assertEqual(self.read(self.work, "extra.py"), "helper\n")
        self.assertEqual(self.git(self.work, "status", "--porcelain").strip(),
                         "")
        # the writer of the commit the replay rewrote still travels with it
        self.assertIn("vibe/mistral-large-4-0", store.writers_for({head}))


class TestRebaseResolution(_RebaseFixture, unittest.TestCase):
    """``fleet-admin rebase --sha <resolved>``: land a reviewed resolution."""

    def setUp(self):
        self.build(self)
        # origin/main moves ahead, so there is something to land a resolution on
        self.upstream = self.advance_origin("app.py", "upstream v2\n")
        self.fetch()

    # -- fixtures ---------------------------------------------------------

    def resolution(self, body="resolved v2\n", message="fix: resolve conflict",
                   signoff=True, extra=None):
        """A resolution commit on top of ``origin/main``, left on a branch."""
        self.git(self.work, "checkout", "-q", "-b", "resolution",
                 "origin/main")
        if extra is not None:
            self.write(self.work, extra[0], extra[1])
        sha = self.commit_file(self.work, "app.py", body, message,
                               signoff=signoff)
        self.git(self.work, "checkout", "-q", "main")
        return sha

    def resolve_commits(self, steps):
        """A resolution on top of ``origin/main``: one commit per step.

        Each step is ``(name, body, message)``, the same shape the local
        commits in these tests are made with, so a step can replay one of them
        exactly (same patch id) or change its patch to resolve the conflict
        (same subject only). The commit is left on its own branch, as a human
        leaves it, and the checkout goes back to ``main``.
        """
        self.git(self.work, "checkout", "-q", "-b", "resolved", "origin/main")
        try:
            shas = [self.commit_file(self.work, name, body, message)
                    for name, body, message in steps]
        finally:
            self.git(self.work, "checkout", "-q", "main")
        return shas

    def project_checkout(self):
        """The project checkout the boss resolved the conflict in.

        It is named by the ``projects.json`` in the executor's own home, with
        the relative path a real runner writes: exactly what the cockpit-built
        executor reads, since the server never passes it ``projects_path``.
        """
        path = os.path.join(self.home, "project")
        self.git(self.root, "clone", "-q", self.origin, path)
        self.git(path, "fetch", "-q", "origin")
        self.git(path, "checkout", "-q", "-B", "main", "origin/main")
        sha = self.commit_file(path, "app.py", "resolved v2\n",
                               "fix: resolve conflict")
        doc = os.path.join(self.home, "projects.json")
        with open(doc, "w", encoding="utf-8") as handle:
            json.dump({"projects": [{"name": admin.PUSH_REPO,
                                     "path": os.path.basename(path)}]},
                      handle)
        return os.path.realpath(path), sha, doc

    # -- the happy path ---------------------------------------------------

    def test_a_resolution_is_fetched_from_the_project_checkout_and_landed(self):
        proj, resolved, _doc = self.project_checkout()
        head_before = self.rev(self.work)
        calls = []
        # no projects_path: this is the executor the cockpit builds
        out = self.rebase(calls, detail={"sha": resolved})
        self.assertEqual(out, "rebase: landed reviewed resolution %s on "
                              "origin/main" % resolved[:7])
        self.assertNotEqual(self.rev(self.work), head_before)
        self.assertEqual(self.rev(self.work), resolved)
        self.assertEqual(self.read(self.work, "app.py"), "resolved v2\n")
        self.assertEqual(self.git(self.work, "status", "--porcelain").strip(),
                         "")
        # fetched from the checkout that holds the object, then moved with
        # reset --keep: never --hard, never a force
        self.assertIn("git -C %s fetch -q %s %s" % (self.work, proj, resolved),
                      calls)
        self.assertIn("git -C %s reset --keep %s" % (self.work, resolved),
                      calls)
        self.assertEqual([line for line in calls
                          if "--hard" in line or "--force" in line], [])

    def test_a_resolution_is_found_in_the_folder_the_cockpit_keeps_it_in(self):
        # No projects list at all, and no projects_path: the checkout the
        # cockpit keeps under its project root is still searched.
        path = os.path.join(self.home, "cockpit-projects", admin.PUSH_REPO)
        os.makedirs(os.path.dirname(path))
        self.git(self.root, "clone", "-q", self.origin, path)
        resolved = self.commit_file(path, "app.py", "resolved v3\n",
                                    "fix: resolve conflict")
        out = self.rebase(detail={"sha": resolved})
        self.assertEqual(out, "rebase: landed reviewed resolution %s on "
                              "origin/main" % resolved[:7])
        self.assertEqual(self.rev(self.work), resolved)
        self.assertEqual(self.read(self.work, "app.py"), "resolved v3\n")

    def test_a_resolution_already_in_the_checkout_needs_no_fetch(self):
        resolved = self.resolution()
        calls = []
        out = self.rebase(calls, detail={"sha": resolved})
        self.assertEqual(out, "rebase: landed reviewed resolution %s on "
                              "origin/main" % resolved[:7])
        self.assertEqual(self.rev(self.work), resolved)
        self.assertEqual([line for line in calls
                          if "fetch -q %s" % self.root in line], [])

    def test_a_reviewed_resolution_lands_when_review_is_enforced(self):
        resolved = self.resolution()
        store = admin.CodeReviewStore(os.path.join(self.root, "reviews.json"))
        tree = self.git(self.work, "rev-parse", "%s^{tree}" % resolved).strip()
        store.record_pass(tree=tree, commit=resolved, base=self.upstream,
                          repo=admin.PUSH_REPO, reviewer="another-model",
                          source="test", chunks=1)
        out = self.rebase(detail={"sha": resolved}, require_review=True,
                          review_store=store)
        self.assertIn("landed reviewed resolution", out)
        self.assertEqual(self.rev(self.work), resolved)

    # -- the refusals -----------------------------------------------------

    def test_a_commit_that_does_not_carry_origin_main_is_refused(self):
        seed = self.git(self.work, "rev-list", "--max-parents=0",
                        "HEAD").strip()
        self.git(self.work, "checkout", "-q", "-b", "stale", seed)
        stale = self.commit_file(self.work, "app.py", "stale v2\n",
                                 "fix: stale")
        self.git(self.work, "checkout", "-q", "main")
        head_before = self.rev(self.work)
        with self.assertRaises(admin.AdminDenied) as caught:
            self.rebase(detail={"sha": stale})
        self.assertIn("origin/main", caught.exception.message)
        self.assertIn("never rewritten", caught.exception.message)
        # nothing moved: the resolution was refused before HEAD was touched
        self.assertEqual(self.rev(self.work), head_before)

    def test_an_unreviewed_resolution_is_refused_when_review_is_enforced(self):
        resolved = self.resolution()
        store = admin.CodeReviewStore(os.path.join(self.root, "reviews.json"))
        head_before = self.rev(self.work)
        with self.assertRaises(admin.AdminDenied) as caught:
            self.rebase(detail={"sha": resolved}, require_review=True,
                        review_store=store)
        self.assertIn("cross-model code review", caught.exception.message)
        self.assertEqual(self.rev(self.work), head_before)

    def test_a_commit_without_the_trailer_is_refused(self):
        resolved = self.resolution(signoff=False)
        head_before = self.rev(self.work)
        with self.assertRaises(admin.AdminDenied) as caught:
            self.rebase(detail={"sha": resolved})
        self.assertIn("Signed-off-by", caught.exception.message)
        self.assertEqual(self.rev(self.work), head_before)

    def test_a_resolution_carrying_a_secret_is_refused(self):
        resolved = self.resolution(extra=("leak.txt",
                                          "token=%s\n" % DIFF_SECRETS[0][1]))
        head_before = self.rev(self.work)
        with self.assertRaises(admin.AdminDenied) as caught:
            self.rebase(detail={"sha": resolved})
        self.assertIn("secret-shaped", caught.exception.message)
        self.assertEqual(self.rev(self.work), head_before)
        self.assertEqual(self.read(self.work, "app.py"), "v1\n")

    # -- the unpushed commits a resolution must not drop -------------------

    def test_a_resolution_without_a_base_is_refused_when_local_commits_exist(self):
        # A resolution built from origin/main alone says nothing about the
        # commit this checkout has and nobody pushed: without --base naming
        # HEAD there is no way to tell that commit was meant to survive.
        ours = self.commit_file(self.work, "a.txt", "one\n", "feat: a one")
        resolved = self.resolution()
        with self.assertRaises(admin.AdminError) as caught:
            self.rebase(detail={"sha": resolved})
        error = caught.exception
        self.assertEqual(error.status, 400)
        self.assertIn("--base", error.message)
        # nothing moved: the refusal came before HEAD was touched
        self.assertEqual(self.rev(self.work), ours)
        self.assertEqual(self.read(self.work, "a.txt"), "one\n")

    def test_a_resolution_against_a_stale_base_is_refused(self):
        # The conflict was reported at one HEAD, then another apply landed a
        # commit here: landing the resolution now would drop that commit, so
        # the stale --base is refused and HEAD stays exactly where it is.
        self.commit_file(self.work, "a.txt", "one\n", "feat: a one")
        stale = self.rev(self.work)
        self.commit_file(self.work, "b.txt", "two\n", "feat: b two")
        head_now = self.rev(self.work)
        resolved = self.resolution()
        with self.assertRaises(admin.AdminError) as caught:
            self.rebase(detail={"sha": resolved, "base": stale})
        error = caught.exception
        self.assertEqual(error.status, 409)
        self.assertIn(stale[:7], error.message)
        self.assertIn(head_now[:7], error.message)
        self.assertEqual(self.rev(self.work), head_now)
        self.assertEqual(self.read(self.work, "b.txt"), "two\n")

    def test_a_resolution_that_drops_a_local_commit_is_refused(self):
        # Two unpushed commits, a resolution that replays only the first: the
        # one it forgot is named, and HEAD is still the commit holding it.
        first = self.commit_file(self.work, "a.txt", "one\n", "feat: a one")
        second = self.commit_file(self.work, "b.txt", "two\n", "feat: b two")
        head_before = self.rev(self.work)
        resolved, = self.resolve_commits([("a.txt", "one\n", "feat: a one")])
        with self.assertRaises(admin.AdminError) as caught:
            self.rebase(detail={"sha": resolved, "base": head_before})
        error = caught.exception
        self.assertEqual(error.status, 409)
        self.assertIn("%s feat: b two" % second[:7], error.message)
        self.assertNotIn(first[:7], error.message)
        self.assertEqual(self.rev(self.work), head_before)
        self.assertEqual(self.read(self.work, "b.txt"), "two\n")

    def test_a_resolution_that_replays_every_local_commit_lands(self):
        # The first local commit is replayed unchanged (same patch id); the
        # second had to change its patch to resolve the conflict, so it is
        # matched by its subject. Both are represented, so the resolution
        # lands and the checkout ends up on it.
        self.commit_file(self.work, "a.txt", "one\n", "feat: a one")
        self.commit_file(self.work, "app.py", "local app\n", "feat: local app")
        head_before = self.rev(self.work)
        resolved = self.resolve_commits([("a.txt", "one\n", "feat: a one"),
                                         ("app.py", "resolved app\n",
                                          "feat: local app")])[-1]
        out = self.rebase(detail={"sha": resolved, "base": head_before})
        self.assertEqual(out, "rebase: landed reviewed resolution %s on "
                              "origin/main" % resolved[:7])
        self.assertEqual(self.rev(self.work), resolved)
        self.assertEqual(self.read(self.work, "a.txt"), "one\n")
        self.assertEqual(self.read(self.work, "app.py"), "resolved app\n")
        self.assertEqual(self.git(self.work, "status", "--porcelain").strip(),
                         "")

    def test_a_local_commit_already_upstream_is_not_dropped(self):
        # One unpushed commit is already on origin/main as an equal patch
        # (cherry-picked there), the other still has to be resolved onto
        # origin/main: a replay would legitimately drop the first, so a
        # resolution that drops it too is not the loss of anyone's work, and
        # only the commit nobody else has may refuse it.
        already = self.commit_file(self.work, "a.txt", "one\n", "feat: a one")
        self.commit_file(self.work, "app.py", "local app\n", "feat: local app")
        head_before = self.rev(self.work)
        self.cherry_pick_upstream(already)
        self.fetch()
        resolved, = self.resolve_commits([("app.py", "resolved app\n",
                                           "feat: local app")])
        out = self.rebase(detail={"sha": resolved, "base": head_before})
        self.assertEqual(out, "rebase: landed reviewed resolution %s on "
                              "origin/main" % resolved[:7])
        self.assertEqual(self.rev(self.work), resolved)
        self.assertEqual(self.read(self.work, "a.txt"), "one\n")
        self.assertEqual(self.read(self.work, "app.py"), "resolved app\n")
        self.assertEqual(self.git(self.work, "status", "--porcelain").strip(),
                         "")

    def test_a_resolution_that_drops_a_commit_upstream_lacks_is_refused(self):
        # The commit missing from the resolution is on nobody's origin/main:
        # a moved origin/main must not vouch for a patch it does not carry.
        self.commit_file(self.work, "a.txt", "one\n", "feat: a one")
        missing = self.commit_file(self.work, "b.txt", "two\n", "feat: b two")
        head_before = self.rev(self.work)
        self.advance_origin()
        self.fetch()
        resolved, = self.resolve_commits([("a.txt", "one\n", "feat: a one")])
        with self.assertRaises(admin.AdminError) as caught:
            self.rebase(detail={"sha": resolved, "base": head_before})
        error = caught.exception
        self.assertEqual(error.status, 409)
        self.assertIn("%s feat: b two" % missing[:7], error.message)
        self.assertEqual(self.rev(self.work), head_before)
        self.assertEqual(self.read(self.work, "b.txt"), "two\n")

    # -- the writers the resolution replaced --------------------------------

    def test_a_resolution_reviewed_within_the_writers_family_is_refused(self):
        # The unpushed commit was written by claude/opus-4. The resolution
        # replaced its sha and its tree, so only the ledger still knows that --
        # and a pass receipt from another opus model is the same family
        # approving its own code, which must never be accepted for the landed
        # range. Both the writer's receipt and the resolution stay put.
        local = self.commit_file(self.work, "a.txt", "one\n", "feat: a one")
        resolved, = self.resolve_commits([("a.txt", "one\n", "feat: a one")])
        store = admin.CodeReviewStore(os.path.join(self.root, "reviews.json"))
        store.record_writer(
            tree=self.git(self.work, "rev-parse", "%s^{tree}" % local).strip(),
            writer="claude/opus-4", commit=local)
        store.record_pass(
            tree=self.git(self.work, "rev-parse",
                          "%s^{tree}" % resolved).strip(),
            commit=resolved, base=self.upstream, repo=admin.PUSH_REPO,
            reviewer="claude/opus-3", source="test", chunks=1)
        with self.assertRaises(admin.AdminDenied) as caught:
            self.rebase(detail={"sha": resolved, "base": local},
                        require_review=True, review_store=store)
        self.assertIn("cross-model code review", caught.exception.message)
        # nothing moved: HEAD is still the commit the writer wrote
        self.assertEqual(self.rev(self.work), local)
        self.assertEqual(self.read(self.work, "a.txt"), "one\n")
        self.assertEqual(store.writers_for([resolved]), [])

    def test_a_landed_resolution_carries_its_original_writers(self):
        # gemini/pro reviewed code claude/opus wrote: a different family, so
        # the resolution lands. The landed commit and its tree then have to
        # name claude/opus in the ledger -- were the writers dropped with the
        # shas the resolution replaced, the next review and push would know of
        # no writer for the range and opus could approve its own code.
        local = self.commit_file(self.work, "a.txt", "one\n", "feat: a one")
        resolved, = self.resolve_commits([("a.txt", "one\n", "feat: a one")])
        store = admin.CodeReviewStore(os.path.join(self.root, "reviews.json"))
        store.record_writer(
            tree=self.git(self.work, "rev-parse", "%s^{tree}" % local).strip(),
            writer="claude/opus", commit=local)
        store.record_pass(
            tree=self.git(self.work, "rev-parse",
                          "%s^{tree}" % resolved).strip(),
            commit=resolved, base=self.upstream, repo=admin.PUSH_REPO,
            reviewer="gemini/pro", source="test", chunks=1)
        out = self.rebase(detail={"sha": resolved, "base": local},
                          require_review=True, review_store=store)
        self.assertEqual(out, "rebase: landed reviewed resolution %s on "
                              "origin/main" % resolved[:7])
        self.assertEqual(self.rev(self.work), resolved)
        landed_tree = self.git(self.work, "rev-parse",
                               "%s^{tree}" % resolved).strip()
        self.assertEqual(store.writers_for([resolved]), ["claude/opus"])
        self.assertEqual(store.writers_for([landed_tree]), ["claude/opus"])


class TestPushExactSha(unittest.TestCase):
    """Real git: a bundle carries the commit unchanged, a patch rewrite cannot.

    A temporary bare origin, a real checkout with two commits ahead of it and a
    real ``~/ao-push`` clone stand in for the fleet. Only the ssh hop and the
    final push are answered here, so the bundle, the fast-forward and the two
    rev-parse reads really run -- which is what proves the sha that lands is
    the sha that was scanned.
    """

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="admin-push-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith("GIT_")}
        self.env.update(HOME=self.root, GIT_CONFIG_NOSYSTEM="1",
                        GIT_TERMINAL_PROMPT="0")
        self.repo = os.path.join(self.root, admin.PUSH_REPO)
        self.origin = os.path.join(self.root, "origin.git")
        self.ao_push = os.path.join(self.root, "ao-push")
        self.calls = []
        self.uploaded = None
        self.staging = None
        self.modes = []
        self.pushes = []
        self.addCleanup(self.tidy)
        self.scan = os.path.join(self.root, "scan.sh")
        with open(self.scan, "w", encoding="utf-8") as handle:
            handle.write("#!/bin/sh\necho '0 hits'\n")
        os.chmod(self.scan, 0o700)
        self.git(["init", "-q", "-b", "main", self.repo], self.root)
        self.commit("chore: seed")
        self.git(["clone", "-q", "--bare", self.repo, self.origin], self.root)
        self.git(["-C", self.repo, "remote", "add", "origin", self.origin],
                 self.root)
        self.git(["-C", self.repo, "fetch", "-q", "origin"], self.root)
        self.commit("feat: one")
        self.commit("feat: two")
        self.git(["clone", "-q", self.origin, self.ao_push], self.root)

    def tidy(self):
        for path in (self.staging, self.uploaded):
            if path and os.path.exists(path):
                os.unlink(path)

    def git(self, argv, cwd):
        proc = subprocess.run(["git"] + list(argv), cwd=cwd, capture_output=True,
                              text=True, env=self.env, timeout=120)
        self.assertEqual(proc.returncode, 0,
                         "%s: %s" % (" ".join(argv), proc.stderr))
        return proc.stdout

    def commit(self, message):
        """One real commit as the fleet identity, signed off, adding a file."""
        name = message.split(": ")[-1].replace(" ", "-") + ".txt"
        with open(os.path.join(self.repo, name), "w", encoding="utf-8") as handle:
            handle.write(message + "\n")
        self.git(["-C", self.repo, "add", "-A"], self.root)
        self.git(["-C", self.repo, "-c", "user.name=" + admin.COMMIT_NAME,
                  "-c", "user.email=" + admin.COMMIT_EMAIL,
                  "commit", "-q", "-s", "-m", message], self.root)

    def runner(self, argv, timeout=None):
        """The local half runs; the ssh hop runs as ``sh -c`` with this HOME.

        The one command that would leave the machine -- the push of main -- is
        recorded instead of run: everything before it is real.
        """
        self.calls.append(list(argv))
        if argv[0] == "scp":
            self.uploaded = argv[-2]
            self.modes.append(os.stat(argv[-2]).st_mode & 0o777)
            self.staging = argv[-1].split(":", 1)[-1]
            shutil.copyfile(argv[-2], self.staging)
            return admin.CommandResult(0, "")
        if argv[0] == "ssh":
            command = argv[2]
            if "push origin HEAD:main" in command:
                self.pushes.append(command)
                return admin.CommandResult(0, "pushed\n")
            proc = subprocess.run(["sh", "-c", command], capture_output=True,
                                  text=True, env=self.env, cwd=self.root,
                                  timeout=120)
            return admin.CommandResult(proc.returncode, proc.stdout, proc.stderr)
        proc = subprocess.run(list(argv), capture_output=True, text=True,
                              env=self.env, cwd=self.root, timeout=120)
        return admin.CommandResult(proc.returncode, proc.stdout, proc.stderr)

    def test_both_commits_land_on_ao_push_with_the_scanned_sha(self):
        head = self.git(["-C", self.repo, "rev-parse", "HEAD"], self.root).strip()
        tree = self.git(["-C", self.repo, "rev-parse", "HEAD^{tree}"],
                        self.root).strip()
        worker = admin.AdminExecutor(ops=FakeOps(), run=self.runner,
                                     privacy_scan=self.scan,
                                     repo_root=self.root, home=self.root)
        out = worker.run_risky("push", {})
        self.assertEqual(self.git(["-C", self.ao_push, "rev-parse", "HEAD"],
                                  self.root).strip(), head)
        self.assertEqual(self.git(["-C", self.ao_push, "rev-parse", "HEAD^{tree}"],
                                  self.root).strip(), tree)
        # both commits arrived, not just the last one: they are objects now
        self.assertEqual(self.git(["-C", self.ao_push, "log", "-2", "--format=%s"],
                                  self.root).splitlines(),
                         ["feat: two", "feat: one"])
        self.assertIn("base: origin/main", out)
        self.assertIn("push: %s -> main on oracle-worker-1" % head[:7], out)
        self.assertEqual(self.pushes, ["git -C ~/ao-push push origin HEAD:main"])
        self.assertNotIn("--force", self.pushes[0])
        # the transfer was one 0600 bundle, and both copies are gone
        self.assertEqual(self.modes, [0o600])
        self.assertTrue(self.staging.startswith("/tmp/fleet-push-"))
        self.assertFalse(os.path.exists(self.uploaded))
        self.assertFalse(os.path.exists(self.staging))


class TestPushBaseSync(unittest.TestCase):
    """A push advances every local ref ``fleet-submit`` reads its base from.

    Real git throughout: a bare origin, an admin repo two commits ahead of it
    and the cockpit's own checkout of the same project still behind both. Only
    the ssh hop and the final push are answered here, so the ref update, the
    fetch out of the local admin repo and the fast-forward really run.
    """

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="admin-sync-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith("GIT_")}
        self.env.update(HOME=self.root, GIT_CONFIG_NOSYSTEM="1",
                        GIT_TERMINAL_PROMPT="0")
        self.repo = os.path.join(self.root, admin.PUSH_REPO)
        self.origin = os.path.join(self.root, "origin.git")
        self.ao_push = os.path.join(self.root, "ao-push")
        self.scan = os.path.join(self.root, "scan.sh")
        self.staged = []
        self.pushes = []
        self.addCleanup(self.tidy)
        with open(self.scan, "w", encoding="utf-8") as handle:
            handle.write("#!/bin/sh\necho '0 hits'\n")
        os.chmod(self.scan, 0o700)
        self.git(["init", "-q", "-b", "main", self.repo], self.root)
        self.commit("chore: seed")
        self.seed = self.rev(self.repo)
        self.git(["clone", "-q", "--bare", self.repo, self.origin], self.root)
        self.git(["-C", self.repo, "remote", "add", "origin", self.origin],
                 self.root)
        self.git(["-C", self.repo, "fetch", "-q", "origin"], self.root)
        self.commit("feat: one")
        self.commit("feat: two")
        self.git(["clone", "-q", self.origin, self.ao_push], self.root)

    def tidy(self):
        for path in self.staged:
            if os.path.exists(path):
                os.unlink(path)

    def git(self, argv, cwd):
        proc = subprocess.run(["git"] + list(argv), cwd=cwd, capture_output=True,
                              text=True, env=self.env, timeout=120)
        self.assertEqual(proc.returncode, 0,
                         "%s: %s" % (" ".join(argv), proc.stderr))
        return proc.stdout

    def rev(self, path, rev="HEAD"):
        return self.git(["-C", path, "rev-parse", rev], self.root).strip()

    def commit(self, message, path=None):
        """One real commit as the fleet identity, signed off, adding a file."""
        path = path or self.repo
        name = message.split(": ")[-1].replace(" ", "-") + ".txt"
        with open(os.path.join(path, name), "w", encoding="utf-8") as handle:
            handle.write(message + "\n")
        self.git(["-C", path, "add", "-A"], self.root)
        self.git(["-C", path, "-c", "user.name=" + admin.COMMIT_NAME,
                  "-c", "user.email=" + admin.COMMIT_EMAIL,
                  "commit", "-q", "-s", "-m", message], self.root)
        return self.rev(path)

    def checkout(self, detach=False, path=None):
        """The cockpit's own checkout of the project, as the runner keeps it."""
        path = path or os.path.join(self.root, "fleet-projects", admin.PUSH_REPO)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.git(["clone", "-q", self.origin, path], self.root)
        if detach:
            self.git(["-C", path, "checkout", "-q", "--detach", self.seed],
                     self.root)
        return os.path.realpath(path)

    def projects(self, *paths):
        """The cockpit's project list, naming the checkouts under test."""
        with open(os.path.join(self.root, "projects.json"), "w",
                  encoding="utf-8") as handle:
            json.dump({"projects": [{"name": admin.PUSH_REPO, "path": path}
                                    for path in paths]}, handle)

    def runner(self, argv, timeout=None):
        """The local half runs; the ssh hop runs as ``sh -c`` with this HOME."""
        if argv[0] == "scp":
            staging = argv[-1].split(":", 1)[-1]
            self.staged.append(staging)
            shutil.copyfile(argv[-2], staging)
            return admin.CommandResult(0, "")
        if argv[0] == "ssh":
            command = argv[2]
            if "push origin HEAD:main" in command:
                self.pushes.append(command)
                return admin.CommandResult(0, "pushed\n")
            proc = subprocess.run(["sh", "-c", command], capture_output=True,
                                  text=True, env=self.env, cwd=self.root,
                                  timeout=120)
            return admin.CommandResult(proc.returncode, proc.stdout, proc.stderr)
        proc = subprocess.run(list(argv), capture_output=True, text=True,
                              env=self.env, cwd=self.root, timeout=120)
        return admin.CommandResult(proc.returncode, proc.stdout, proc.stderr)

    def push(self):
        worker = admin.AdminExecutor(ops=FakeOps(), run=self.runner,
                                     privacy_scan=self.scan,
                                     repo_root=self.root, home=self.root)
        return worker.run_risky("push", {})

    def test_the_admin_repos_origin_main_advances_to_head(self):
        head = self.rev(self.repo)
        self.assertEqual(self.rev(self.repo, "refs/remotes/origin/main"),
                         self.seed)
        out = self.push()
        self.assertEqual(self.rev(self.repo, "refs/remotes/origin/main"), head)
        self.assertIn("base sync: %s origin/main -> %s"
                      % (self.repo, head[:7]), out)
        self.assertEqual(self.pushes, ["git -C ~/ao-push push origin HEAD:main"])

    def test_a_detached_project_checkout_is_fast_forwarded(self):
        head = self.rev(self.repo)
        checkout = self.checkout(detach=True)
        self.assertEqual(self.rev(checkout), self.seed)
        out = self.push()
        self.assertEqual(self.rev(checkout), head)
        self.assertEqual(self.rev(checkout, "refs/remotes/origin/main"), head)
        self.assertIn("base sync: %s -> %s (detached)" % (checkout, head[:7]),
                      out)
        # a fast-forward, never a rewrite: the old commit is still an ancestor
        self.git(["-C", checkout, "merge-base", "--is-ancestor", self.seed,
                  "HEAD"], self.root)

    def test_a_branch_project_checkout_is_fast_forwarded(self):
        head = self.rev(self.repo)
        self.projects(os.path.join(self.root, "fleet-projects",
                                   admin.PUSH_REPO))
        checkout = self.checkout()
        self.assertEqual(self.git(["-C", checkout, "rev-parse", "--abbrev-ref",
                                   "HEAD"], self.root).strip(), "main")
        out = self.push()
        self.assertEqual(self.rev(checkout), head)
        self.assertEqual(self.rev(checkout, "refs/remotes/origin/main"), head)
        self.assertIn("base sync: %s -> %s (on main)" % (checkout, head[:7]), out)

    def test_a_dirty_project_checkout_is_skipped_and_keeps_its_edits(self):
        checkout = self.checkout()
        notes = os.path.join(checkout, "seed.txt")
        with open(notes, "a", encoding="utf-8") as handle:
            handle.write("work in progress\n")
        out = self.push()
        # the push landed and the operator's own edit is still there
        self.assertEqual(self.pushes, ["git -C ~/ao-push push origin HEAD:main"])
        self.assertEqual(self.rev(checkout), self.seed)
        with open(notes, encoding="utf-8") as handle:
            self.assertIn("work in progress", handle.read())
        self.assertIn("push: %s -> main on oracle-worker-1"
                      % self.rev(self.repo)[:7], out)
        self.assertIn("base sync: warning: %s has uncommitted changes" % checkout,
                      out)

    def test_a_diverged_project_checkout_is_skipped_without_rewriting(self):
        checkout = self.checkout()
        local = self.commit("feat: local only", path=checkout)
        out = self.push()
        self.assertEqual(self.pushes, ["git -C ~/ao-push push origin HEAD:main"])
        self.assertEqual(self.rev(checkout), local)
        self.assertTrue(os.path.exists(os.path.join(checkout, "local-only.txt")))
        self.assertIn("base sync: warning: %s has diverged" % checkout, out)

    def test_a_configured_project_list_names_the_checkout_to_sync(self):
        head = self.rev(self.repo)
        checkout = self.checkout(
            path=os.path.join(self.root, "other", admin.PUSH_REPO))
        os.makedirs(os.path.join(self.root, "config"))
        with open(os.path.join(self.root, "config", "runner.json"), "w",
                  encoding="utf-8") as handle:
            json.dump({"projects": [
                {"name": admin.PUSH_REPO,
                 "path": os.path.join("..", "other", admin.PUSH_REPO)}]}, handle)
        worker = admin.AdminExecutor(ops=FakeOps(), run=self.runner,
                                    privacy_scan=self.scan,
                                    repo_root=self.root, home=self.root,
                                    projects_path="~/config/runner.json")
        out = worker.run_risky("push", {})
        self.assertEqual(self.rev(checkout), head)
        self.assertIn("base sync: %s -> %s (on main)" % (checkout, head[:7]), out)

    def test_the_admin_repo_itself_and_duplicates_are_never_synced(self):
        checkout = self.checkout()
        folder = os.path.dirname(checkout)
        self.projects(self.repo, checkout,
                      os.path.join(folder, "..", "fleet-projects",
                                   admin.PUSH_REPO))
        out = self.push()
        lines = [line for line in out.splitlines()
                 if line.startswith("base sync: %s ->" % checkout)]
        self.assertEqual(len(lines), 1)
        self.assertNotIn("base sync: %s ->" % os.path.realpath(self.repo), out)
        self.assertNotIn("has uncommitted changes", out)


class TestRestartExecution(unittest.TestCase):
    """``fleet-cockpit``'s restart is handed to a helper that outlives us."""

    def test_restarting_the_queue_runs_synchronously(self):
        run = FakeRunner([admin.CommandResult(0, ""),
                          admin.CommandResult(0, "active\n")])
        spawn = FakeSpawn()
        out = executor(run=run, spawn=spawn).run_risky(
            "restart", {"service": "fleet-queue"})
        self.assertEqual(run.calls[0], ["systemctl", "--user", "restart",
                                        "fleet-queue.service"])
        self.assertEqual(run.calls[1], ["systemctl", "--user", "is-active",
                                        "fleet-queue.service"])
        self.assertIn("fleet-queue: active", out)
        self.assertEqual(spawn.scripts, [])

    def test_restarting_the_cockpit_is_detached_and_never_inline(self):
        run = FakeRunner()
        spawn = FakeSpawn()
        out = executor(run=run, spawn=spawn).run_risky(
            "restart", {"service": "fleet-cockpit"})
        # nothing restarted the service this handler runs in, inline
        self.assertEqual(run.calls, [])
        self.assertEqual(len(spawn.scripts), 1)
        script = spawn.scripts[0]
        compile(script, "deferred", "exec")
        payload = deferred_payload(script)
        self.assertEqual(payload["steps"],
                         [{"do": "restart", "service": "fleet-cockpit"},
                          {"do": "wait_active", "service": "fleet-cockpit"}])
        self.assertEqual(payload["delay"], admin.DEFERRED_DELAY)
        self.assertIn("handed to a detached helper", out)
        self.assertNotIn("CommandResult", out)


class TestActivation(unittest.TestCase):
    """The careful order: pause, backups, queue first, runners, cockpit, resume."""

    def test_the_plan_pauses_before_swapping_and_resumes_last(self):
        steps = admin.activation_steps(SHA, "/home/op")
        phases = [step.phase for step in steps]
        self.assertEqual(phases, sorted(phases))
        self.assertEqual(phases[0], 0)
        self.assertEqual(phases[-1], 8)
        pause = [step for step in steps if step.ops_action == "pause"]
        resume = [step for step in steps if step.ops_action == "resume"]
        self.assertEqual([step.runner for step in pause],
                         ["vivobook", "worker1", "oracle-main"])
        self.assertEqual([step.runner for step in resume],
                         ["vivobook", "worker1", "oracle-main"])
        self.assertEqual([step.host for step in steps if step.phase == 2].count(
            "oracle-worker-1"), 2)  # tree backup + the sqlite queue.db backup
        # only the pre-flight, the pauses, the backups, the swaps and the
        # runner restarts run inline; everything from the cockpit on is deferred
        self.assertEqual([step.deferred["do"] for step in steps if step.deferred],
                         ["restart", "wait_active", "machines", "resume",
                          "resume", "resume", "runners"])

    def test_local_paths_carry_no_tilde(self):
        for step in admin.activation_steps(SHA, "/home/op"):
            if step.host not in (None, "vivobook"):
                continue
            for arg in step.argv:
                self.assertFalse(arg.startswith("~"), (step.what, arg))
        trees = " ".join(" ".join(step.argv) for step in
                         admin.activation_steps(SHA, "/home/op"))
        self.assertIn("/home/op/fleet-run", trees)

    def test_the_cookpit_hosts_own_tree_queue_and_runner_are_local(self):
        """A cockpit on worker-1 swaps worker-1 here and dials vivobook instead."""
        steps = admin.activation_steps(SHA, "/home/op", "oracle-worker-1")
        # worker-1 is never a remote host: no step names it, and the steps that
        # are its work carry no host at all (they run here) with the home
        # already expanded, so no local argv can carry a literal ~
        self.assertEqual([step.what for step in steps
                          if step.host == "oracle-worker-1"], [])
        for step in steps:
            self.assertTrue(step.host in (None, "vivobook", "oracle-main-fleet"),
                            step.what)
            if step.host is None:
                for arg in step.argv:
                    self.assertFalse(arg.startswith("~"), (step.what, arg))
        local = " ".join(" ".join(step.argv) for step in steps if step.host is None)
        self.assertIn("/home/op/fleet-run", local)
        self.assertIn("restart fleet-queue.service", local)
        # the queue still comes first, and it is the local one
        prepared = [step for step in steps if step.phase in (4, 5)]
        self.assertIsNone(prepared[0].host)
        self.assertEqual(prepared[0].argv[-1], "fleet-queue.service")
        self.assertIsNone(prepared[1].host)
        # vivobook is the remote side now: tree swapped and runner restarted
        # over ssh, in the remote ~/fleet-run spelling
        vivobook = " ".join(" ".join(step.argv) for step in steps
                            if step.host == "vivobook")
        self.assertIn("--detach %s" % SHA, vivobook)
        self.assertIn("~/fleet-run", vivobook)
        self.assertIn("fleet-runner.service", vivobook)
        # the deferred tail still restarts the cockpit this helper runs on
        self.assertEqual([step.deferred["do"] for step in steps if step.deferred],
                         ["restart", "wait_active", "machines", "resume",
                          "resume", "resume", "runners"])

    def test_the_gpu_checkout_on_worker1_follows_the_same_commit(self):
        """~/fleet-gpu-run is worker-1's own checkout, run by fleet-gpu.service:
        it moves with the activation, right after fleet-queue answers again."""
        steps = admin.activation_steps(SHA, "/home/op")
        gpu = [step for step in steps
               if any(arg == admin._UPDATE_GPU_RUN_SCRIPT for arg in step.argv)]
        self.assertEqual(len(gpu), 1)
        step = gpu[0]
        self.assertEqual(step.host, "oracle-worker-1")
        self.assertEqual(step.phase, 4)
        self.assertEqual(step.argv[:3], ["python3", "-c",
                                         admin._UPDATE_GPU_RUN_SCRIPT])
        # the whole commit, the seven characters every backup carries, and the
        # ssh spelling of worker-1's own tree and queue database
        self.assertEqual(step.argv[3:], [SHA, SHA[:7], "~/fleet-gpu-run",
                                         "~/.fleet-queue/queue.db"])
        whats = [other.what for other in steps]
        self.assertEqual(whats.index(step.what),
                         whats.index("fleet-queue is active") + 1)
        # a cockpit that runs on worker-1 swaps its own GPU checkout here, with
        # no literal ~ in an argv that never sees a shell
        local = [other for other in admin.activation_steps(
                     SHA, "/home/op", "oracle-worker-1")
                 if any(arg == admin._UPDATE_GPU_RUN_SCRIPT for arg in other.argv)]
        self.assertEqual(len(local), 1)
        self.assertIsNone(local[0].host)
        self.assertEqual(local[0].argv[3:],
                         [SHA, SHA[:7], "/home/op/fleet-gpu-run",
                          "/home/op/.fleet-queue/queue.db"])

    def test_the_companion_restart_never_touches_the_gpu_service(self):
        """fleet-gpu.service runs from ~/fleet-gpu-run, and ``fleet-run`` is a
        substring of that path: the companion restart must skip it by name, or
        it could restart the service out from under a GPU job."""
        script = admin._RESTART_COMPANION_SERVICES_SCRIPT
        skip = None
        for node in ast.parse(script).body:
            if (isinstance(node, ast.Assign)
                    and getattr(node.targets[0], "id", "") == "skip"):
                skip = set(ast.literal_eval(node.value))
        self.assertIsNotNone(skip)
        for unit in ("fleet-gpu.service", "fleet-queue.service",
                     "fleet-runner.service", "fleet-cockpit.service"):
            self.assertIn(unit, skip)
        # the Phase 5 verify walks the same ``fleet-*.service`` glob and matches
        # ``fleet-run`` inside ``fleet-gpu-run`` too: it skips it by name as well
        self.assertIn("'fleet-gpu.service'", admin._VERIFY_HOST_SERVICES_SCRIPT)

    def test_the_restarts_are_in_the_required_order(self):
        run = FakeRunner()
        ops = FakeOps()
        spawn = FakeSpawn()
        executor(ops=ops, run=run, spawn=spawn).run_risky("activate",
                                                         {"sha": SHA})
        argv = run.argv()
        queue = next(index for index, line in enumerate(argv)
                     if "restart fleet-queue.service" in line)
        runners = next(index for index, line in enumerate(argv)
                       if "restart fleet-runner.service" in line)
        self.assertLess(queue, runners)
        self.assertFalse([line for line in argv if "restart fleet-cockpit" in line])
        self.assertEqual(ops.calls[0], ("preflight",))
        # every pause is before anything was swapped, and no resume runs here:
        # the resumes are the helper's, so a restart can never strand a runner
        self.assertEqual([call for call in ops.calls
                          if call[0] in ("preflight", "pause", "resume")],
                         [("preflight",), ("pause", "vivobook"),
                          ("pause", "worker1"), ("pause", "oracle-main")])
        self.assertEqual(len(spawn.scripts), 1)
        script = spawn.scripts[0]
        compile(script, "deferred", "exec")
        payload = deferred_payload(script)
        self.assertEqual([step["do"] for step in payload["steps"]],
                         ["restart", "wait_active", "machines", "resume",
                          "resume", "resume", "runners"])
        self.assertEqual([step.get("runner") for step in payload["steps"]
                          if step["do"] == "resume"],
                         ["vivobook", "worker1", "oracle-main"])
        self.assertTrue([step for step in payload["steps"]
                         if step["do"] in ("resume", "runners")
                         and "token_file" in step])
        # the queue token is named by file, never copied into the script
        self.assertNotIn("Authorization", script.split("def get(")[0])

    def test_a_failed_step_stops_the_activation_without_resuming(self):
        # The queue restart fails: no runner restart, no helper, no resume.
        results = [admin.CommandResult(0, "ok")] * 11
        results.append(admin.CommandResult(1, "Job for fleet-queue.service failed"))
        run = FakeRunner(results)
        ops = FakeOps()
        spawn = FakeSpawn()
        with self.assertRaises(admin.AdminError) as caught:
            executor(ops=ops, run=run, spawn=spawn).run_risky("activate",
                                                             {"sha": SHA})
        self.assertEqual(caught.exception.status, 502)
        self.assertIn("fleet-queue", caught.exception.message)
        self.assertFalse([call for call in ops.calls if call[0] == "resume"])
        self.assertFalse([line for line in run.argv() if "fleet-runner" in line])
        self.assertEqual(spawn.scripts, [])

    def test_the_vivobook_backup_is_idempotent_like_the_remote_ones(self):
        steps = admin.activation_steps(SHA, "/home/op")
        local = [step for step in steps
                 if step.phase == 2 and step.host in (None, "vivobook")]
        self.assertEqual(len(local), 1)
        argv = local[0].argv
        self.assertEqual(argv[:2], ["sh", "-c"])
        self.assertIn("test -e /home/op/fleet-run.pre-%s" % SHA[:7], argv[2])
        self.assertIn("|| cp -a /home/op/fleet-run /home/op/fleet-run.pre-%s"
                      % SHA[:7], argv[2])
        self.assertNotIn(SHA, argv[2])  # the long name is never a backup name
        # the same shape the two remote hosts use: an existing backup is kept
        remote = [step for step in steps if step.phase == 2
                  and step.host == "oracle-worker-1"
                  and "fleet-run" in " ".join(step.argv)]
        self.assertEqual(remote[0].argv[:2], ["sh", "-c"])
        self.assertTrue(remote[0].argv[2].startswith("test -e "))

    def test_a_failed_backup_resumes_what_phase_one_paused(self):
        # The vivobook backup is the first step after the pauses: failing there
        # must not leave the whole fleet paused with nothing swapped.
        ops = FakeOps()
        spawn = FakeSpawn()
        # The first answer is the rollback probe (``rev-parse HEAD``, which is
        # not a checkout here), the second the backup that fails.
        run = FakeRunner([admin.CommandResult(0, ""),
                          admin.CommandResult(1, "", "cp: cannot stat")])
        with self.assertRaises(admin.AdminError) as caught:
            executor(ops=ops, run=run, spawn=spawn).run_risky("activate",
                                                             {"sha": SHA})
        self.assertEqual(caught.exception.status, 502)
        self.assertIn("cannot stat", caught.exception.message)
        self.assertIn("resumed", caught.exception.message)
        self.assertEqual([call for call in ops.calls
                          if call[0] in ("pause", "resume")],
                         [("pause", "vivobook"), ("pause", "worker1"),
                          ("pause", "oracle-main"), ("resume", "vivobook"),
                          ("resume", "worker1"), ("resume", "oracle-main")])
        self.assertEqual(spawn.scripts, [])

    def test_a_resume_that_fails_does_not_hide_the_real_cause(self):
        class Stuck(FakeOps):
            def resume(self, runner):
                self.calls.append(("resume", runner))
                if runner == "worker1":
                    raise admin.AdminError(502, "the queue is down")

        ops = Stuck()
        run = FakeRunner([admin.CommandResult(0, ""),
                          admin.CommandResult(1, "", "no space left")])
        with self.assertRaises(admin.AdminError) as caught:
            executor(ops=ops, run=run, spawn=FakeSpawn()).run_risky(
                "activate", {"sha": SHA})
        self.assertEqual(caught.exception.status, 502)
        self.assertIn("no space left", caught.exception.message)
        self.assertIn("resumed vivobook, oracle-main", caught.exception.message)
        self.assertIn("could not resume worker1", caught.exception.message)

    def test_the_machines_api_is_verified_before_the_cockpit_moves(self):
        calls = []

        def probe():
            calls.append(True)
            return 401, 200

        out = executor(run=FakeRunner(), spawn=FakeSpawn(),
                       probe_machines=probe).run_risky("activate", {"sha": SHA})
        self.assertEqual(calls, [True])
        self.assertIn("machines: 401 bare, 200 with a token", out)

    def test_a_machines_api_answering_wrongly_stops_the_activation(self):
        for pair in ((200, 200), (401, 403), (0, 0)):
            with self.assertRaises(admin.AdminError) as caught:
                executor(run=FakeRunner(), spawn=FakeSpawn(),
                         probe_machines=lambda pair=pair: pair).run_risky(
                             "activate", {"sha": SHA})
            self.assertEqual(caught.exception.status, 502)
            self.assertIn("expected 401 and 200", caught.exception.message)

    def test_preflight_refuses_a_busy_fleet(self):
        ops = FakeOps(runners=[{"runner": "vivobook", "online": True,
                                "paused": False, "health": {"ok": True},
                                "task_id": "t-busy"}])

        class Busy(admin.AdminOps):
            def __init__(self, inner):
                self.inner = inner
                self.calls = []

            def runners(self):
                return self.inner.runners()

            def preflight(self):
                self.paused = True
                raise admin.AdminError(409, "pre-flight failed: vivobook still "
                                            "has task t-busy")

            def pause(self, runner):
                raise AssertionError("nothing may pause after a failed preflight")

        with self.assertRaises(admin.AdminError) as caught:
            executor(ops=Busy(ops), run=FakeRunner(),
                     spawn=FakeSpawn()).run_risky("activate", {"sha": SHA})
        self.assertEqual(caught.exception.status, 409)
        self.assertIn("t-busy", caught.exception.message)

    def test_no_activation_command_touches_a_forbidden_place(self):
        run = FakeRunner()
        spawn = FakeSpawn()
        executor(run=run, spawn=spawn).run_risky("activate", {"sha": SHA})
        for line in run.argv() + [spawn.text()]:
            lowered = line.casefold()
            self.assertNotIn("myprod", lowered)
            self.assertNotIn("--force", lowered)
            self.assertNotIn("sudo", lowered)
            self.assertNotIn("rm -rf", lowered)
            self.assertNotIn("fleet@oracle-worker-1", lowered)

    def test_a_short_sha_is_resolved_before_the_marker_and_the_helper(self):
        run, spawn = FakeRunner(), FakeSpawn()
        worker = executor(run=run, spawn=spawn)
        out = worker.run_risky("activate", {"sha": SHA[:7]})
        self.assertIn("handed to a detached helper", out)
        # the marker names the whole commit, so the duplicate check after the
        # restart -- and the one a whole-sha card makes -- agree on it
        marker = worker.activation_marker()
        self.assertEqual((marker["sha"], marker["short"]), (SHA, SHA[:7]))
        # resolved once, up front, and every swap names the whole commit
        self.assertEqual(
            [line for line in run.argv() if "%s^{commit}" % SHA[:7] in line],
            ["git -C %s rev-parse --verify --quiet %s^{commit}"
             % (worker.repo_path(admin.PUSH_REPO), SHA[:7])])
        self.assertIn("--detach %s" % SHA, " ".join(run.argv()))
        # the short form stays where it belongs: the backup names
        self.assertIn("fleet-run.pre-%s" % SHA[:7], " ".join(run.argv()))

    def test_a_short_sha_the_repository_cannot_resolve_is_refused_early(self):
        # Nothing is recorded and nothing runs: an unresolvable short form is
        # refused before a runner is paused or a marker is written.
        spawn = FakeSpawn()

        class Unresolvable(FakeRunner):
            def __call__(self, argv, timeout=None):
                if "rev-parse" in argv:
                    self.calls.append(list(argv))
                    return admin.CommandResult(128, "", "unknown revision")
                return super().__call__(argv, timeout)

        worker = executor(run=Unresolvable(), spawn=spawn)
        with self.assertRaises(admin.AdminError) as caught:
            worker.run_risky("activate", {"sha": SHA[:7]})
        self.assertEqual(caught.exception.status, 400)
        self.assertIn(SHA[:7], caught.exception.message)
        self.assertEqual(worker.activation_marker(), {})
        self.assertEqual(spawn.scripts, [])


class TestActivationGuard(unittest.TestCase):
    """One commit is activated once.

    The marker lives in the executor's own home (a throwaway here), so these
    tests drive the very file the server writes: a duplicate card, a repeated
    poll and the cockpit the activation restarted all read it.
    """

    def mark(self, worker, sha, state, updated=None):
        os.makedirs(worker.activation_state_dir, mode=0o700, exist_ok=True)
        with open(worker.activation_state_path, "w", encoding="utf-8") as handle:
            json.dump({"sha": sha, "short": sha[:7], "state": state,
                       "updated": time.time() if updated is None else updated},
                      handle)
        os.chmod(worker.activation_state_path, 0o600)

    def test_the_same_sha_is_never_activated_twice(self):
        ops, run, spawn = FakeOps(), FakeRunner(), FakeSpawn()
        worker = executor(ops=ops, run=run, spawn=spawn)
        worker.run_risky("activate", {"sha": SHA})
        calls, commands = list(ops.calls), list(run.calls)
        scripts = len(spawn.scripts)
        with self.assertRaises(admin.AdminError) as caught:
            worker.run_risky("activate", {"sha": SHA})
        self.assertEqual(caught.exception.status, 409)
        self.assertIn("already applied", caught.exception.message)
        self.assertIn(SHA[:7], caught.exception.message)
        # nothing paused, nothing swapped, no second helper
        self.assertEqual(ops.calls, calls)
        self.assertEqual(run.calls, commands)
        self.assertEqual(len(spawn.scripts), scripts)

    def test_a_short_sha_is_the_same_activation_as_the_whole_one(self):
        worker = executor()
        worker.run_risky("activate", {"sha": SHA})
        with self.assertRaises(admin.AdminError) as caught:
            worker.run_risky("activate", {"sha": SHA[:7]})
        self.assertEqual(caught.exception.status, 409)
        self.assertIn("already applied", caught.exception.message)
        # ... and the other way round, with the marker holding the short form
        other = executor()
        self.mark(other, SHA[:7], "applied")
        with self.assertRaises(admin.AdminError) as caught:
            other.run_risky("activate", {"sha": SHA})
        self.assertEqual(caught.exception.status, 409)

    def test_a_second_executor_on_the_same_home_refuses_the_same_sha(self):
        # This is the cockpit the activation restarted: the memory is gone, the
        # marker in the home is not.
        first = executor()
        first.run_risky("activate", {"sha": SHA})
        second = executor(home=first.home)
        with self.assertRaises(admin.AdminError) as caught:
            second.run_risky("activate", {"sha": SHA})
        self.assertEqual(caught.exception.status, 409)

    def test_an_activation_already_in_flight_refuses_a_second_card(self):
        marker_home = executor().home
        worker = executor(home=marker_home)
        self.mark(worker, SHA, "in-flight")
        ops, run, spawn = FakeOps(), FakeRunner(), FakeSpawn()
        worker = executor(ops=ops, run=run, spawn=spawn, home=marker_home)
        with self.assertRaises(admin.AdminError) as caught:
            worker.run_risky("activate", {"sha": SHA[:7]})
        self.assertEqual(caught.exception.status, 409)
        self.assertIn("already in flight", caught.exception.message)
        self.assertEqual(ops.calls, [])      # nothing was even paused
        self.assertEqual(run.calls, [])
        self.assertEqual(spawn.scripts, [])

    def test_a_stale_in_flight_marker_does_not_block_the_retry(self):
        # A helper that died before it finished must not lock the commit out
        # for good: past the window, the human's retry is allowed through.
        marker_home = executor().home
        self.mark(executor(home=marker_home), SHA, "in-flight",
                  updated=time.time() - admin.ACTIVATION_STALE_AFTER - 1.0)
        spawn = FakeSpawn()
        out = executor(spawn=spawn, home=marker_home).run_risky(
            "activate", {"sha": SHA})
        self.assertIn("handed to a detached helper", out)
        self.assertEqual(len(spawn.scripts), 1)

    def test_another_commit_is_never_blocked_by_this_one(self):
        marker_home = executor().home
        self.mark(executor(home=marker_home), "b" * 40, "applied")
        spawn = FakeSpawn()
        out = executor(spawn=spawn, home=marker_home).run_risky(
            "activate", {"sha": SHA})
        self.assertIn("handed to a detached helper", out)
        self.assertEqual(len(spawn.scripts), 1)

    def test_a_busy_preflight_records_the_activation_as_waiting(self):
        class Busy(admin.AdminOps):
            def runners(self):
                return "vivobook online health=ok task=t-busy"

            def preflight(self):
                raise admin.AdminError(409, "pre-flight failed: vivobook still "
                                            "has task t-busy")

            def pause(self, runner):
                raise AssertionError("nothing may pause after a failed preflight")

        worker = executor(ops=Busy())
        with self.assertRaises(admin.AdminError) as caught:
            worker.run_risky("activate", {"sha": SHA})
        self.assertEqual(caught.exception.status, 409)
        # nothing ran, so nothing was swapped: the commit is only *waiting* for
        # that runner, which is what lets the same sha be tried again
        marker = worker.activation_marker()
        self.assertEqual((marker["sha"], marker["state"]), (SHA, "waiting"))
        self.assertEqual(stat.S_IMODE(
            os.stat(worker.activation_state_path).st_mode), 0o600)
        spawn = FakeSpawn()
        out = executor(spawn=spawn, home=worker.home).run_risky(
            "activate", {"sha": SHA})
        self.assertIn("handed to a detached helper", out)
        self.assertEqual(len(spawn.scripts), 1)
        self.assertEqual(executor(home=worker.home).activation_marker()["state"],
                         "applied")

    def test_the_marker_is_private_and_holds_no_secret(self):
        worker = executor()
        worker.run_risky("activate", {"sha": SHA})
        self.assertEqual(stat.S_IMODE(
            os.stat(worker.activation_state_dir).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(
            os.stat(worker.activation_state_path).st_mode), 0o600)
        with open(worker.activation_state_path, encoding="utf-8") as handle:
            text = handle.read()
        marker = json.loads(text)
        self.assertEqual(marker["sha"], SHA)
        self.assertEqual(marker["short"], SHA[:7])
        self.assertEqual(marker["state"], "applied")
        # a marker is a name and a state, never a command or a token
        for word in ("token", "Authorization", "systemctl", "ssh", "sudo"):
            self.assertNotIn(word, text)


class TestActivationBackupNames(unittest.TestCase):
    """Every backup of one commit carries the same seven characters."""

    FULL = "9a93386299ed0f2f4b7d2b0a5a4a1b2c3d4e5f60"

    def backups(self, sha, home="/home/op"):
        """The tree backups -- the ones whose argv *is* a backup command.

        The queue db's own step carries the backup script's source as one argv
        element, and so does the GPU checkout's, so each of them is tested by
        its tag argument instead.
        """
        return [step for step in admin.activation_steps(sha, home)
                if any(".pre-" in arg for arg in step.argv)
                and admin._QUEUE_BACKUP_SCRIPT not in step.argv
                and admin._UPDATE_GPU_RUN_SCRIPT not in step.argv]

    def test_a_whole_sha_never_names_a_backup(self):
        steps = self.backups(self.FULL)
        self.assertTrue(steps)
        for step in steps:
            for arg in step.argv:
                if ".pre-" in arg:
                    self.assertIn(".pre-" + self.FULL[:7], arg)
                    self.assertNotIn(self.FULL, arg)

    def test_the_short_and_the_whole_sha_build_the_same_backups(self):
        short = [step.argv for step in self.backups(self.FULL[:7])]
        whole = [step.argv for step in self.backups(self.FULL)]
        self.assertEqual(short, whole)

    def test_the_queue_backup_is_given_the_short_sha(self):
        steps = [step for step in admin.activation_steps(self.FULL, "/home/op")
                 if any(arg == admin._QUEUE_BACKUP_SCRIPT for arg in step.argv)]
        self.assertEqual(len(steps), 1)
        argv = steps[0].argv
        self.assertEqual(argv[-1], self.FULL[:7])
        self.assertNotIn(self.FULL, argv)

    def test_the_gpu_checkout_is_given_the_short_sha_too(self):
        # The script names its own backup ``<tree>.pre-<tag>`` from the second
        # argument: the whole commit it checks out, the seven characters every
        # backup carries.
        steps = [step for step in admin.activation_steps(self.FULL, "/home/op")
                 if any(arg == admin._UPDATE_GPU_RUN_SCRIPT for arg in step.argv)]
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0].argv[3:], [self.FULL, self.FULL[:7],
                                             "~/fleet-gpu-run",
                                             "~/.fleet-queue/queue.db"])


class TestDeferredScript(unittest.TestCase):
    """The deferred helper's PAYLOAD is a python literal holding valid json."""

    STEPS = [
        {"do": "restart", "service": "fleet-cockpit"},
        {"do": "resume", "runner": "oracle-main", "url": "http://127.0.0.1:9/",
         "token_file": "/tmp/fleet-tokens.json",
         "retry": True, "fallback": None, "count": 3,
         "note": 'a "quoted" value with an \'apostrophe\''},
        {"do": "machines", "on": False,
         "label": "line\nbreak\tand a backslash \\ here"},
    ]

    def test_the_payload_round_trips_every_step_value(self):
        script = admin.deferred_script(self.STEPS, delay=2.5)
        self.assertEqual(deferred_payload(script),
                         {"delay": 2.5, "steps": self.STEPS})

    def test_the_generated_helper_loads_and_decodes_its_payload(self):
        # The whole program is compiled and exec'd as a module, never run as
        # __main__: the payload is set, no service is restarted, no runner is
        # resumed. Nothing here reaches systemctl or the network.
        script = admin.deferred_script(self.STEPS, delay=0)
        namespace = {"__name__": "fleet_deferred_helper"}
        exec(compile(script, "deferred", "exec"), namespace)
        self.assertEqual(namespace["PAYLOAD"],
                         {"delay": 0.0, "steps": self.STEPS})
        self.assertEqual(sorted(namespace["HANDLERS"]),
                         ["machines", "resume", "runners"])


class TestDeferredProgram(unittest.TestCase):
    """The helper always resumes every runner, whatever happened before.

    The program is exec'd as a module (never run as ``__main__``), its own
    ``get``/``post``/``systemctl`` are replaced by recorders, and its backoff is
    zero: what is asserted is the order of the resumes and the fact that they
    happen at all, never a real service or a real socket.
    """

    RUNNERS = ("vivobook", "worker1", "oracle-main")

    def setUp(self):
        self.token_file = os.path.join(tempfile.mkdtemp(prefix="deferred-"),
                                       "tokens.json")
        self.addCleanup(shutil.rmtree, os.path.dirname(self.token_file), True)
        with open(self.token_file, "w", encoding="utf-8") as handle:
            handle.write("queue-token\n")
        os.chmod(self.token_file, 0o600)

    def steps(self):
        steps = [{"do": "restart", "service": "fleet-cockpit"},
                 {"do": "wait_active", "service": "fleet-cockpit"},
                 {"do": "machines", "url": "http://127.0.0.1:9/v1/machines"}]
        for runner in self.RUNNERS:
            steps.append({"do": "resume", "runner": runner,
                          "url": "http://127.0.0.1:9/",
                          "token_file": self.token_file})
        steps.append({"do": "runners", "url": "http://127.0.0.1:9/",
                      "token_file": self.token_file})
        return steps

    def program(self, machines_status=401, restart_ok=True, post_answers=None,
                listed=None, extra=()):
        """Exec the helper and wire its four outside calls to recorders."""
        script = admin.deferred_script(self.steps(), delay=0)
        namespace = {"__name__": "fleet_deferred_helper"}
        exec(compile(script, "deferred", "exec"), namespace)
        namespace["RESUME_BACKOFF"] = 0.0
        self.posted = []
        self.machines = 0
        answers = list(post_answers or [])
        proc = admin.CommandResult(0 if restart_ok else 1, "active", "boom")

        def fake_systemctl(*args):
            return proc

        healthy = json.dumps([
            {"runner": runner, "online": True, "paused": False,
             "health": {"ok": True}, "task_id": None}
            for runner in (listed or self.RUNNERS)] + list(extra)).encode("utf-8")

        def fake_get(url, token="", timeout=15):
            if "/v1/runners" in url:      # the final "everyone is back" check
                return 200, healthy
            self.machines += 1
            return machines_status, b""

        def fake_post(url, token, body, timeout=30):
            self.posted.append(body.get("runner") if isinstance(body, dict) else body)
            if answers:
                return answers.pop(0)
            return 200, b""

        class FakeTime:
            """No real sleeping: the backoff and the restart wait are asserted,
            not endured."""

            @staticmethod
            def sleep(_seconds):
                return None

            @staticmethod
            def time():
                return time.time()

        namespace["systemctl"] = fake_systemctl
        namespace["get"] = fake_get
        namespace["post"] = fake_post
        namespace["time"] = FakeTime
        namespace["POLL"] = 0.0
        out = io.StringIO()

        def run():
            with contextlib.redirect_stdout(out):
                return namespace["main"]()

        return run, out

    def test_every_runner_is_resumed_when_the_machines_check_fails(self):
        run, out = self.program(machines_status=200)   # 200, not the 401 it needs
        code = run()
        self.assertEqual(self.posted, list(self.RUNNERS))
        self.assertEqual(code, 1)                      # a failure was reported
        self.assertIn("machines", out.getvalue())
        self.assertIn("resumes: vivobook, worker1, oracle-main", out.getvalue())

    def test_every_runner_is_resumed_when_the_cockpit_will_not_restart(self):
        run, out = self.program(restart_ok=False)
        code = run()
        self.assertEqual(self.posted, list(self.RUNNERS))
        self.assertEqual(code, 1)
        self.assertIn("step restart failed", out.getvalue())
        self.assertIn("resumes: vivobook, worker1, oracle-main", out.getvalue())

    def test_the_last_check_ignores_a_gpu_runner_but_not_a_missing_normal_one(self):
        for state in ({"online": False, "task_id": None, "health": None},
                      {"online": True, "task_id": "t-gpu", "health": {"ok": True}}):
            gpu = {"runner": "gpu-laptop", "paused": False, **state}
            run, out = self.program(extra=[gpu])
            self.assertEqual(run(), 0, out.getvalue())
            run, out = self.program(listed=self.RUNNERS[1:], extra=[gpu])
            self.assertEqual(run(), 1)
            self.assertIn("runner vivobook is not listed", out.getvalue())

    def test_a_healthy_tail_resumes_once_and_says_so(self):
        run, out = self.program()
        code = run()
        self.assertEqual(code, 0)
        self.assertEqual(self.posted, list(self.RUNNERS))
        self.assertIn("done: every runner resumed", out.getvalue())

    def test_a_busy_queue_is_retried_before_a_runner_is_called_paused(self):
        # worker1 answers 503 twice, then accepts the resume.
        run, out = self.program(post_answers=[(200, b""), (503, b""), (503, b""),
                                              (204, b""), (200, b"")])
        code = run()
        self.assertEqual(code, 0)
        self.assertEqual(self.posted,
                         ["vivobook", "worker1", "worker1", "worker1",
                          "oracle-main"])
        self.assertIn("resume worker1: attempt 1/3 failed", out.getvalue())

    def test_one_runner_that_never_comes_back_does_not_hide_the_others(self):
        # worker1 refuses every attempt: the other two are still resumed and the
        # failure is named in the log, not raised over them.
        run, out = self.program(post_answers=[(200, b""), (503, b""), (503, b""),
                                              (503, b""), (200, b"")])
        code = run()
        self.assertEqual(code, 1)
        self.assertIn("oracle-main", self.posted)
        self.assertIn("resumes: vivobook, oracle-main", out.getvalue())
        self.assertIn("STILL PAUSED worker1", out.getvalue())


class TestDeferredMachinesRetry(unittest.TestCase):
    """``machines(step)`` waits for the restarted cockpit's api to answer.

    ``fleet-cockpit.service`` is ``Type=simple``: systemd reports it active as
    soon as the process starts, seconds before its python has bound port 8788.
    The first request after the restart is therefore a refused connection, which
    is the restart still settling -- not a reason to roll the trees back. The
    program is exec'd as a module and driven through its own ``machines``, with
    a virtual clock, so nothing here opens a socket or sleeps.
    """

    URL = "http://127.0.0.1:9/v1/machines"

    def program(self):
        """Exec the helper and wire its clock and its one request to recorders."""
        script = admin.deferred_script([{"do": "machines", "url": self.URL}],
                                       delay=0)
        namespace = {"__name__": "fleet_deferred_helper"}
        exec(compile(script, "deferred", "exec"), namespace)
        self.sleeps = []
        self.calls = 0

        class FakeTime:
            now = 1000.0

            @classmethod
            def sleep(cls, seconds):
                cls.now += float(seconds)
                self.sleeps.append(float(seconds))

            @classmethod
            def time(cls):
                return cls.now

        namespace["time"] = FakeTime
        return namespace

    def answer(self, namespace, answers):
        """Point ``get`` at a scripted list: a status, or an exception to raise."""
        pending = list(answers)

        def fake_get(url, token="", timeout=15):
            self.calls += 1
            answer = pending.pop(0) if len(pending) > 1 else pending[0]
            if isinstance(answer, BaseException):
                raise answer
            return answer, b""

        namespace["get"] = fake_get

    @staticmethod
    def refused():
        return SystemExit("cannot reach %s: [Errno 111] Connection refused"
                          % TestDeferredMachinesRetry.URL)

    def test_a_refused_connection_is_retried_until_the_401_arrives(self):
        for index, failure in enumerate((
                self.refused(),
                urllib.error.URLError(OSError(111, "Connection refused")),
                OSError(111, "Connection refused"))):
            with self.subTest(failure=type(failure).__name__):
                namespace = self.program()
                self.answer(namespace, [failure] * 3 + [401])
                step = {"do": "machines", "url": self.URL, "timeout": 30.0,
                        "poll": 0.5}
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    namespace["machines"](step)
                self.assertEqual(self.calls, 4)
                self.assertEqual(self.sleeps, [0.5, 0.5, 0.5])
                self.assertIn("machines: 401 bare", out.getvalue())

    def test_a_port_that_never_opens_fails_after_the_timeout(self):
        namespace = self.program()
        self.answer(namespace, [self.refused()])
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                namespace["machines"]({"do": "machines", "url": self.URL,
                                       "timeout": 5.0, "poll": 1.0})
        self.assertIn("cannot reach", str(caught.exception))
        # one last try on the deadline: five waits of one second, six requests
        self.assertEqual(self.sleeps, [1.0] * 5)
        self.assertEqual(self.calls, 6)

    def test_the_step_defaults_wait_thirty_seconds_at_half_second_polls(self):
        namespace = self.program()
        self.answer(namespace, [self.refused()])
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit):
                namespace["machines"]({"do": "machines", "url": self.URL})
        self.assertEqual(len(self.sleeps), 60)
        self.assertEqual(set(self.sleeps), {0.5})

    def test_a_wrong_http_answer_fails_at_once(self):
        namespace = self.program()
        self.answer(namespace, [200])
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                namespace["machines"]({"do": "machines", "url": self.URL,
                                       "timeout": 5.0, "poll": 1.0})
        self.assertIn("answered 200 without a token", str(caught.exception))
        self.assertEqual(self.calls, 1)
        self.assertEqual(self.sleeps, [])

    def test_another_failure_is_never_retried(self):
        namespace = self.program()
        self.answer(namespace, [SystemExit("the url names no host")])
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                namespace["machines"]({"do": "machines", "url": self.URL})
        self.assertIn("names no host", str(caught.exception))
        self.assertEqual(self.calls, 1)
        self.assertEqual(self.sleeps, [])


class TestDetachedSpawn(unittest.TestCase):
    """The helper outlives the request, its socket and even the cockpit."""

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="detached-home-")
        self.addCleanup(shutil.rmtree, self.home, True)

    def spawn_with(self, launcher):
        worker = admin.AdminExecutor(ops=FakeOps(), run=FakeRunner(),
                                     home=self.home)
        started = []

        class FakePopen:
            def __init__(self, argv, **kwargs):
                started.append((list(argv), kwargs))

        real_popen = admin.subprocess.Popen
        real_which = admin.shutil.which
        admin.subprocess.Popen = FakePopen
        admin.shutil.which = lambda name: launcher
        try:
            result = worker.spawn("print('hi')\n", "fleet-deferred-activate-abcd1234")
        finally:
            admin.subprocess.Popen = real_popen
            admin.shutil.which = real_which
        return result, started

    def test_the_helper_is_its_own_session_with_its_output_in_a_log(self):
        result, started = self.spawn_with(None)
        self.assertTrue(result.ok, result.text())
        self.assertEqual(len(started), 1)
        argv, kwargs = started[0]
        # its own session: a boss turn timeout, a closed socket or a killed
        # process group cannot take the tail with it
        self.assertIs(kwargs["start_new_session"], True)
        self.assertIs(kwargs["close_fds"], True)
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stdout"], kwargs["stderr"])
        self.assertTrue(kwargs["stdout"].name.endswith("deferred.log"))
        # the script and its directory are private, and it runs under python
        self.assertTrue(os.path.basename(argv[0]).startswith("python"), argv[0])
        path = argv[1]
        self.assertTrue(os.path.basename(path) == "deferred.py")
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode),
                         0o700)
        self.assertIn("deferred.log", result.text())

    def test_systemd_run_gives_it_a_transient_unit_of_its_own(self):
        # systemd-run --user puts the helper outside the cockpit's cgroup, so
        # restarting fleet-cockpit cannot kill the helper restarting it.
        result, started = self.spawn_with("/usr/bin/systemd-run")
        self.assertTrue(result.ok, result.text())
        argv, _kwargs = started[0]
        self.assertEqual(argv[:5], ["/usr/bin/systemd-run", "--user", "--collect",
                                    "--quiet", "--unit"])
        self.assertEqual(argv[5], "fleet-deferred-activate-abcd1234.service")


class TestQueueBackupScript(unittest.TestCase):
    """The remote backup is atomic and 0600, for the db and the token file."""

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="queue-backup-")
        self.addCleanup(shutil.rmtree, self.home, True)
        self.queue = os.path.join(self.home, ".fleet-queue")
        os.makedirs(self.queue, mode=0o700)
        import sqlite3
        con = sqlite3.connect(os.path.join(self.queue, "queue.db"))
        with con:
            con.execute("CREATE TABLE t (x INTEGER)")
            con.execute("INSERT INTO t VALUES (1)")
        con.close()
        with open(os.path.join(self.queue, "tokens.json"), "w",
                  encoding="utf-8") as handle:
            handle.write('{"chat": []}\n')
        os.chmod(os.path.join(self.queue, "tokens.json"), 0o600)

    def test_the_backup_is_written_atomically_and_only_its_owner_reads_it(self):
        env = dict(os.environ, HOME=self.home)
        proc = subprocess.run([sys.executable, "-c", admin._QUEUE_BACKUP_SCRIPT,
                               "c7dfa73"], capture_output=True, text=True,
                              env=env, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("integrity_check = ok", proc.stdout)
        db_copy = os.path.join(self.queue, "queue.db.pre-c7dfa73")
        tokens_copy = os.path.join(self.queue, "tokens.json.pre-c7dfa73")
        for path in (db_copy, tokens_copy):
            self.assertTrue(os.path.exists(path))
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        # no temp file was left behind
        leftovers = [name for name in os.listdir(self.queue)
                     if name.startswith(".")]
        self.assertEqual(leftovers, [])

    def test_an_existing_backup_is_kept(self):
        path = os.path.join(self.queue, "queue.db.pre-c7dfa73")
        shutil.copyfile(os.path.join(self.queue, "queue.db"), path)
        os.chmod(path, 0o600)
        before = os.stat(path).st_mtime_ns
        env = dict(os.environ, HOME=self.home)
        proc = subprocess.run([sys.executable, "-c", admin._QUEUE_BACKUP_SCRIPT,
                               "c7dfa73"], capture_output=True, text=True,
                              env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("already present, kept", proc.stdout)
        self.assertEqual(os.stat(path).st_mtime_ns, before)

    def test_a_whole_sha_is_still_stored_under_the_short_name(self):
        # The script shortens whatever tag it is handed, so the queue db and the
        # token file can never split into a short and a long backup.
        env = dict(os.environ, HOME=self.home)
        proc = subprocess.run([sys.executable, "-c", admin._QUEUE_BACKUP_SCRIPT,
                               SHA], capture_output=True, text=True,
                              env=env, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("integrity_check = ok", proc.stdout)
        for name in ("queue.db", "tokens.json"):
            self.assertTrue(os.path.exists(
                os.path.join(self.queue, "%s.pre-%s" % (name, SHA[:7]))))
            self.assertFalse(os.path.exists(
                os.path.join(self.queue, "%s.pre-%s" % (name, SHA))))


class TestGpuRunUpdate(unittest.TestCase):
    """worker-1's GPU checkout moves with the commit, but only while idle.

    The script is run for real against a bare origin, a real clone standing in
    for ``~/fleet-gpu-run``, a temp ``queue.db`` and a fake ``systemctl`` on
    ``PATH``: what matters is that a GPU job in flight leaves both the tree and
    ``fleet-gpu.service`` exactly as they are.
    """

    def setUp(self):
        import sqlite3
        self.sqlite3 = sqlite3
        self.root = tempfile.mkdtemp(prefix="gpu-run-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.bin = os.path.join(self.root, "bin")
        os.makedirs(self.bin)
        self.log = os.path.join(self.root, "systemctl.log")
        self.fake_systemctl()
        self.origin = os.path.join(self.root, "origin.git")
        os.makedirs(self.origin)
        git(["init", "--bare", "-q", "-b", "main"], self.origin)
        seed = os.path.join(self.root, "seed")
        os.makedirs(seed)
        git(["init", "-q", "-b", "main"], seed)
        self.first = self.commit(seed, "one\n", "chore: one")
        git(["push", "-q", self.origin, "main"], seed)
        # worker-1's GPU checkout, cloned and left on the commit it runs now
        self.gpu = os.path.join(self.root, "fleet-gpu-run")
        git(["clone", "-q", self.origin, self.gpu], self.root)
        # the commit the activation moves it to, pushed only now, so the script
        # has to fetch it there itself
        self.second = self.commit(seed, "one\ntwo\n", "chore: two")
        git(["push", "-q", self.origin, "main"], seed)
        self.queue = os.path.join(self.root, ".fleet-queue")
        os.makedirs(self.queue)
        self.queue_db = os.path.join(self.queue, "queue.db")

    def fake_systemctl(self):
        """A ``systemctl --user`` that records its argv and answers like an
        active, enabled unit: is-active prints ``active``, the rest exit 0."""
        path = os.path.join(self.bin, "systemctl")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("#!/bin/sh\n"
                         "echo \"$@\" >> '%s'\n"
                         "for arg in \"$@\"; do\n"
                         "  case \"$arg\" in\n"
                         "    is-active) echo active; exit 0 ;;\n"
                         "    is-enabled) exit 0 ;;\n"
                         "    restart) exit 0 ;;\n"
                         "  esac\n"
                         "done\n"
                         "exit 0\n" % self.log)
        os.chmod(path, 0o755)

    def commit(self, repo, content, message):
        with open(os.path.join(repo, "gpu_job.py"), "w", encoding="utf-8") as handle:
            handle.write(content)
        git(["add", "gpu_job.py"], repo)
        git(["-c", "user.name=Test", "-c", "user.email=test@example.com",
             "commit", "-q", "-m", message], repo)
        return git(["rev-parse", "HEAD"], repo).strip()

    def make_queue(self, task_tags=None, runner_tags=None, open_attempt=False):
        """A queue.db shaped the way the runner writes it: JSON list columns."""
        con = self.sqlite3.connect(self.queue_db)
        try:
            with con:
                con.execute("CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, "
                            "status TEXT, require_tags TEXT)")
                con.execute("CREATE TABLE IF NOT EXISTS attempts (id TEXT PRIMARY "
                            "KEY, runner TEXT, ended REAL)")
                con.execute("CREATE TABLE IF NOT EXISTS runners (runner TEXT "
                            "PRIMARY KEY, tags TEXT, opt_in_tags TEXT, "
                            "providers TEXT)")
                for index, tags in enumerate(task_tags or ()):
                    con.execute("INSERT INTO tasks VALUES (?, 'running', ?)",
                                ("t%d" % index, json.dumps(tags)))
                if runner_tags is not None:
                    con.execute("INSERT INTO runners VALUES (?, ?, ?, ?)",
                                ("gpu-laptop", json.dumps(runner_tags), "[]", "[]"))
                if open_attempt:
                    con.execute("INSERT INTO attempts VALUES ('a1', 'gpu-laptop', "
                                "NULL)")
        finally:
            con.close()

    def run_script(self, tree=None, mode=None):
        argv = [sys.executable, "-c", admin._UPDATE_GPU_RUN_SCRIPT,
                self.second, self.second[:7], tree or self.gpu, self.queue_db]
        if mode:
            argv.append(mode)
        env = dict(os.environ)
        env["PATH"] = self.bin + os.pathsep + env.get("PATH", "")
        return subprocess.run(argv, capture_output=True, text=True, env=env,
                              timeout=120)

    def calls(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log, "r", encoding="utf-8") as handle:
            return [line.strip() for line in handle if line.strip()]

    def restarts(self):
        return [line for line in self.calls() if "restart" in line]

    def head(self, tree):
        return git(["rev-parse", "HEAD"], tree).strip()

    def backup(self):
        return "%s.pre-%s" % (self.gpu, self.second[:7])

    def test_a_missing_gpu_checkout_is_skipped_cleanly(self):
        proc = self.run_script(tree=os.path.join(self.root, "nowhere"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("gpu-run: not installed, skipped", proc.stdout)
        self.assertEqual(self.calls(), [])

    def test_a_running_gpu_task_leaves_the_tree_and_the_service_alone(self):
        self.make_queue(task_tags=[["gpu"]])
        before = self.head(self.gpu)
        proc = self.run_script()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("gpu-run: skipped (GPU job running)", proc.stdout)
        self.assertEqual(self.head(self.gpu), before)
        self.assertEqual(self.restarts(), [])
        self.assertFalse(os.path.exists(self.backup()))

    def test_an_open_attempt_on_a_gpu_runner_also_holds_the_tree(self):
        self.make_queue(runner_tags=["gpu", "linux"], open_attempt=True)
        before = self.head(self.gpu)
        proc = self.run_script()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("gpu-run: skipped (GPU job running)", proc.stdout)
        self.assertEqual(self.head(self.gpu), before)
        self.assertEqual(self.restarts(), [])

    def test_an_unreadable_queue_db_is_never_taken_for_an_idle_fleet(self):
        with open(self.queue_db, "wb") as handle:
            handle.write(b"this is not a queue database\n")
        before = self.head(self.gpu)
        proc = self.run_script()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("gpu-run: skipped (GPU job running)", proc.stdout)
        self.assertEqual(self.head(self.gpu), before)
        self.assertEqual(self.restarts(), [])

    def test_an_idle_fleet_updates_the_tree_and_restarts_the_service(self):
        # a running task that is not a GPU one, and a runner without the tag
        self.make_queue(task_tags=[["cpu", "linux"]], runner_tags=["cpu"])
        proc = self.run_script()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("gpu-run: updated to %s" % self.second[:7], proc.stdout)
        self.assertEqual(self.head(self.gpu), self.second)
        # the backup is the tree as it was, and it is only made once
        self.assertTrue(os.path.isdir(self.backup()))
        self.assertEqual(self.head(self.backup()), self.first)
        self.assertTrue([line for line in self.restarts()
                         if "fleet-gpu.service" in line])
        again = self.run_script()
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(self.head(self.gpu), self.second)

    def test_a_rollback_puts_the_tree_back_and_restarts_the_service(self):
        self.make_queue()
        self.assertEqual(self.run_script().returncode, 0)
        proc = self.run_script(mode="rollback")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("gpu-run: restored to %s" % self.first[:7], proc.stdout)
        self.assertEqual(self.head(self.gpu), self.first)
        self.assertTrue([line for line in self.restarts()
                         if "fleet-gpu.service" in line])

    def test_the_helper_carries_the_gpu_rollback_in_whole(self):
        """The detached helper has no cockpit module next to it: it carries the
        GPU updater itself, quoted into one shell command per host."""
        plan = {"rollback_sha": self.first, "activation_sha": self.second,
                "rollback_tree": "/home/op/fleet-run", "rollback_hosts": [],
                "local_host": "vivobook", "gpu_tree": "/home/op/fleet-gpu-run",
                "gpu_queue_db": "/home/op/.fleet-queue/queue.db"}
        script = admin.deferred_script([], delay=0, rollback=plan)
        namespace = {"__name__": "fleet_deferred_helper"}
        exec(compile(script, "deferred", "exec"), namespace)
        self.assertEqual(namespace["GPU_RUN_SCRIPT"], admin._UPDATE_GPU_RUN_SCRIPT)
        command = namespace["gpu_run_rollback_command"](
            self.second, "~/fleet-gpu-run", "~/.fleet-queue/queue.db")
        self.assertTrue(command.startswith("python3 -c "))
        self.assertTrue(command.endswith(" rollback"))
        self.assertIn("~/fleet-gpu-run", command)
        self.assertIn("~/.fleet-queue/queue.db", command)
        self.assertIn(self.second[:7], command)


class TestDeferredGpuRollback(unittest.TestCase):
    """A rollback puts worker-1's GPU checkout back before its services.

    The generated helper is exec'd as a module with its own ``run``,
    ``systemctl``, ``restart`` and notice/alert calls replaced by recorders: the
    order of the commands is what is asserted, never a real host.
    """

    FAILED = "a" * 40
    PREV = "b" * 40

    def plan(self, **overrides):
        plan = {"activation_sha": self.FAILED, "rollback_sha": self.PREV,
                "rollback_tree": "/home/op/fleet-run",
                "rollback_hosts": [], "local_host": "oracle-worker-1",
                "gpu_tree": "/home/op/fleet-gpu-run",
                "gpu_queue_db": "/home/op/.fleet-queue/queue.db"}
        plan.update(overrides)
        return plan

    def program(self, plan):
        script = admin.deferred_script([], delay=0, rollback=plan)
        namespace = {"__name__": "fleet_deferred_helper"}
        exec(compile(script, "deferred", "exec"), namespace)
        self.calls = []

        def fake_run(argv, timeout=None):
            self.calls.append(list(argv))
            return 0, ""

        namespace["run"] = fake_run
        namespace["systemctl"] = lambda *args: admin.CommandResult(0, "active")
        namespace["restart"] = lambda service: self.calls.append(
            ["restart", service])
        namespace["wait_active"] = lambda service: "active"
        namespace["record_rollback"] = lambda plan, reason: None
        namespace["write_notices"] = lambda payload: None
        namespace["alert"] = lambda plan, message: False
        return namespace

    def gpu_call(self):
        for call in self.calls:
            if admin._UPDATE_GPU_RUN_SCRIPT in call:
                return call
        return None

    def test_a_worker_one_cockpit_puts_the_gpu_checkout_back_first(self):
        namespace = self.program(self.plan())
        namespace["rollback"](self.plan(), "the machines check failed")
        gpu = self.gpu_call()
        self.assertIsNotNone(gpu)
        self.assertEqual(gpu[:5], ["python3", "-c", admin._UPDATE_GPU_RUN_SCRIPT,
                                   self.FAILED, self.FAILED[:7]])
        self.assertEqual(gpu[5:], ["/home/op/fleet-gpu-run",
                                   "/home/op/.fleet-queue/queue.db", "rollback"])
        self.assertLess(self.calls.index(gpu),
                        self.calls.index(["restart", "fleet-queue"]))

    def test_a_remote_worker_one_is_told_to_put_it_back_before_its_services(self):
        plan = self.plan(local_host="vivobook", rollback_hosts=["oracle-worker-1"])
        namespace = self.program(plan)
        namespace["rollback"](plan, "the machines check failed")
        queue = "systemctl --user restart fleet-queue.service"
        ssh = [call for call in self.calls if call[0] == "ssh"]
        self.assertTrue([call for call in ssh if queue in call[2]])
        gpu = [call for call in ssh if " rollback" in call[2]]
        self.assertEqual(len(gpu), 1)
        self.assertEqual(gpu[0][1], "oracle-worker-1")
        self.assertIn("~/fleet-gpu-run", gpu[0][2])
        self.assertIn("~/.fleet-queue/queue.db", gpu[0][2])
        self.assertLess(self.calls.index(gpu[0]),
                        self.calls.index([call for call in ssh
                                          if queue in call[2]][0]))


class TestDryRun(unittest.TestCase):
    """The diagnostics mode reports the command and runs nothing."""

    def test_a_dry_run_executor_runs_no_subprocess(self):
        worker = admin.AdminExecutor(ops=FakeOps(), dry_run=True,
                                     repo_root="/repos",
                                     privacy_scan="/scan.sh")
        out = worker.run_risky("restart", {"service": "fleet-cockpit"})
        self.assertIn("fleet-cockpit:", out)
        self.assertIn("would run:", out)

    def test_a_dry_run_activation_walks_the_whole_plan(self):
        worker = admin.AdminExecutor(ops=FakeOps(), dry_run=True,
                                     repo_root="/repos")
        out = worker.run_risky("activate", {"sha": SHA})
        self.assertIn("== 4: restart fleet-queue first (worker1)", out)
        self.assertIn("fleet-queue.service", out)
        self.assertIn("handed to a detached helper", out)


class _StubCockpit:
    """A loopback stand-in for the cockpit's own two admin routes.

    ``auto`` answers the way the server answers an auto-approved action: the
    card is already approved, nothing is pending, and the helper is expected to
    say so instead of waiting for a human.
    """

    def __init__(self, decision="approve", auto=False):
        self.decision = decision
        self.auto = bool(auto)
        self.calls = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _answer(self, status, doc):
                body = json.dumps(doc).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                stub.calls.append((self.path, self.headers.get("Authorization"),
                                   body))
                if self.path == "/v1/admin/run":
                    if body.get("action") == "status":
                        self._answer(200, {"ok": True, "status": "done",
                                           "output": "2 machines, 3 tasks"})
                        return
                    card = {"id": "c0ffee", "summary": "Restart the thing",
                            "status": "approved" if stub.auto else "pending"}
                    self._answer(202, {"ok": False,
                                       "status": card["status"],
                                       "auto_approved": stub.auto,
                                       "confirm": card})
                    return
                self._answer(404, {"error": "not found"})

            def do_GET(self):
                stub.calls.append((self.path, self.headers.get("Authorization"),
                                   None))
                if self.path == "/v1/admin/pending/c0ffee":
                    if stub.decision == "approve":
                        self._answer(200, {"confirm": "c0ffee", "status": "done",
                                           "output": "ran it"})
                    else:
                        self._answer(200, {"confirm": "c0ffee",
                                           "status": "cancelled"})
                    return
                self._answer(404, {"error": "unknown"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()

    @property
    def url(self):
        return "http://127.0.0.1:%d" % self.server.server_address[1]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class TestInstalledHelper(unittest.TestCase):
    """The helper text the server deploys (never a secret in it)."""

    def test_the_helper_reads_its_wiring_from_the_environment(self):
        script = admin.FLEET_ADMIN_SCRIPT
        for name in ("FLEET_ADMIN_URL", "FLEET_ADMIN_TOKEN",
                     "FLEET_ADMIN_CONVERSATION"):
            self.assertIn(name, script)
        self.assertIn("/v1/admin/run", script)
        self.assertIn("/v1/admin/pending/", script)
        self.assertIn("Cancelled by user", script)
        self.assertNotIn("print(token", script)
        self.assertNotIn("sys.stdout.write(token", script)

    def test_the_helper_is_a_valid_python_script(self):
        compile(admin.FLEET_ADMIN_SCRIPT, "fleet-admin", "exec")

    def test_installing_refreshes_a_helper_from_an_earlier_cockpit(self):
        home = tempfile.mkdtemp(prefix="fleet-admin-home-")
        self.addCleanup(shutil.rmtree, home, True)
        directory = cockpit_server.install_fleet_admin(home)
        self.assertEqual(directory, os.path.join(home, "admin-bin"))
        path = os.path.join(directory, "fleet-admin")
        self.assertEqual(stat.S_IMODE(os.stat(directory).st_mode), 0o700)
        with open(path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), admin.FLEET_ADMIN_SCRIPT)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o700)

        # a helper the previous cockpit left behind (the old hour-long wait)
        # is replaced by this build's short one
        stale = admin.FLEET_ADMIN_SCRIPT.replace("CONFIRM_WAIT = 120.0",
                                                 "CONFIRM_WAIT = 3600.0")
        self.assertNotEqual(stale, admin.FLEET_ADMIN_SCRIPT)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(stale)
        os.chmod(path, 0o644)
        self.assertEqual(cockpit_server.install_fleet_admin(home), directory)
        with open(path, encoding="utf-8") as handle:
            refreshed = handle.read()
        self.assertEqual(refreshed, admin.FLEET_ADMIN_SCRIPT)
        self.assertIn("CONFIRM_WAIT = 120.0", refreshed)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o700)

        # ... and a helper that is already this build's is left alone
        stamp = os.stat(path).st_mtime_ns
        cockpit_server.install_fleet_admin(home)
        self.assertEqual(os.stat(path).st_mtime_ns, stamp)

    def test_a_safe_action_answers_first_and_a_risky_one_waits(self):
        stub = _StubCockpit()
        self.addCleanup(stub.close)
        path = os.path.join(tempfile.mkdtemp(prefix="fleet-admin-"), "fleet-admin")
        self.addCleanup(shutil.rmtree, os.path.dirname(path), True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(admin.FLEET_ADMIN_SCRIPT)
        os.chmod(path, 0o700)
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
               "FLEET_ADMIN_URL": stub.url,
               "FLEET_ADMIN_TOKEN": "t0ken-" + "a" * 20,
               "FLEET_ADMIN_CONVERSATION": "c-boss"}

        safe = subprocess.run([sys.executable, path, "status"], env=env,
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(safe.returncode, 0, safe.stderr)
        self.assertIn("2 machines, 3 tasks", safe.stdout)
        # the helper never prints its token
        self.assertNotIn(env["FLEET_ADMIN_TOKEN"], safe.stdout + safe.stderr)

        risky = subprocess.run([sys.executable, path, "restart",
                                "--service", "fleet-cockpit"], env=env,
                               capture_output=True, text=True, timeout=120)
        self.assertEqual(risky.returncode, 0, risky.stderr)
        self.assertIn("waiting for your y/n", risky.stdout)
        self.assertIn("ran it", risky.stdout)
        self.assertNotIn(env["FLEET_ADMIN_TOKEN"], risky.stdout + risky.stderr)
        # it presented the token as a bearer header, never in a url
        self.assertTrue(all("/v1/admin/pending/c0ffee" in call[0]
                            for call in stub.calls[-1:]))
        self.assertEqual(stub.calls[-1][1], "Bearer " + env["FLEET_ADMIN_TOKEN"])

    def test_an_auto_approved_action_says_so_and_prints_its_output(self):
        stub = _StubCockpit(auto=True)
        self.addCleanup(stub.close)
        directory = tempfile.mkdtemp(prefix="fleet-admin-")
        self.addCleanup(shutil.rmtree, directory, True)
        path = os.path.join(directory, "fleet-admin")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(admin.FLEET_ADMIN_SCRIPT)
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
               "FLEET_ADMIN_URL": stub.url,
               "FLEET_ADMIN_TOKEN": "t0ken-" + "c" * 20,
               "FLEET_ADMIN_CONVERSATION": "c-boss"}
        proc = subprocess.run([sys.executable, path, "activate", "--sha", SHA],
                              env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        # the card was already approved by policy: no "waiting", no ping, and
        # the action's own output is printed through
        self.assertIn("auto-approved: Restart the thing", proc.stdout)
        self.assertNotIn("waiting for your y/n", proc.stdout)
        self.assertIn("ran it", proc.stdout)
        self.assertNotIn(env["FLEET_ADMIN_TOKEN"], proc.stdout + proc.stderr)
        # it still read the card it was given, with the token as a header only
        self.assertTrue(all("/v1/admin/pending/c0ffee" in call[0]
                            for call in stub.calls[-1:]))
        self.assertEqual(stub.calls[-1][1], "Bearer " + env["FLEET_ADMIN_TOKEN"])

    def test_a_cancelled_card_exits_non_zero_and_runs_nothing(self):
        stub = _StubCockpit(decision="cancel")
        self.addCleanup(stub.close)
        directory = tempfile.mkdtemp(prefix="fleet-admin-")
        self.addCleanup(shutil.rmtree, directory, True)
        path = os.path.join(directory, "fleet-admin")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(admin.FLEET_ADMIN_SCRIPT)
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
               "FLEET_ADMIN_URL": stub.url,
               "FLEET_ADMIN_TOKEN": "t0ken-" + "b" * 20,
               "FLEET_ADMIN_CONVERSATION": "c-boss"}
        proc = subprocess.run([sys.executable, path, "activate",
                               "--sha", SHA], env=env, capture_output=True,
                              text=True, timeout=120)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Cancelled by user", proc.stdout)

    def test_without_its_wiring_the_helper_refuses(self):
        directory = tempfile.mkdtemp(prefix="fleet-admin-")
        self.addCleanup(shutil.rmtree, directory, True)
        path = os.path.join(directory, "fleet-admin")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(admin.FLEET_ADMIN_SCRIPT)
        proc = subprocess.run([sys.executable, path, "status"],
                              env={"PATH": os.environ.get("PATH", "")},
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("not running inside the boss conversation", proc.stderr)


class ExtractTaskReviewersTest(unittest.TestCase):
    """_extract_task_reviewers handles dict, JSON-string, and plain verdicts."""

    def test_dict_verdict_extracts_passing_reviewer_and_all_writers(self):
        detail = {
            "attempts": [
                {"kind": "worker", "provider": "vibe",
                 "model": "deepseek-v4-1-flash-1017", "verdict": None},
                {"kind": "review", "provider": "claude", "model": "opus",
                 "verdict": {"verdict": "reject", "reason": "fix edge case"}},
                {"kind": "worker", "provider": "antigravity",
                 "model": "Gemini Neon (High)", "verdict": None},
                {"kind": "review", "provider": "claude", "model": "opus",
                 "verdict": {"verdict": "pass", "reason": ""}},
            ]
        }
        reviewer, writers = admin.AdminExecutor._extract_task_reviewers(detail)
        self.assertEqual(reviewer, "claude/opus")
        self.assertEqual(writers, [
            "vibe/deepseek-v4-1-flash-1017",
            "antigravity/Gemini Neon (High)",
        ])

    def test_json_string_and_plain_string_verdicts(self):
        for verdict in ('{"verdict": "pass", "reason": ""}', "pass", "PASS"):
            detail = {
                "attempts": [
                    {"kind": "worker", "provider": "vibe", "model": "m1"},
                    {"kind": "review", "provider": "claude", "model": "sonnet",
                     "verdict": verdict},
                ]
            }
            reviewer, writers = admin.AdminExecutor._extract_task_reviewers(detail)
            self.assertEqual(reviewer, "claude/sonnet", verdict)
            self.assertEqual(writers, ["vibe/m1"], verdict)

    def test_non_pass_verdicts_are_not_accepted(self):
        for verdict in ({"verdict": "reject", "reason": "no"},
                        '{"verdict": "reject"}', "reject", None, "", {}):
            detail = {
                "attempts": [
                    {"kind": "worker", "provider": "vibe", "model": "m1"},
                    {"kind": "review", "provider": "claude", "model": "sonnet",
                     "verdict": verdict},
                ]
            }
            reviewer, _ = admin.AdminExecutor._extract_task_reviewers(detail)
            self.assertEqual(reviewer, "", verdict)


class CheckCommitsMergePRTest(unittest.TestCase):
    """_check_commits allows signed-off merge commits of external contributor PRs
    while still enforcing identity on first-parent commits and no AI lines anywhere."""

    def _git(self, repo, *args, name=None, email=None):
        env = dict(os.environ)
        env["GIT_AUTHOR_NAME"] = name or admin.COMMIT_NAME
        env["GIT_AUTHOR_EMAIL"] = email or admin.COMMIT_EMAIL
        env["GIT_COMMITTER_NAME"] = name or admin.COMMIT_NAME
        env["GIT_COMMITTER_EMAIL"] = email or admin.COMMIT_EMAIL
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        proc = subprocess.run(["git", "-C", str(repo), *args],
                              env=env, capture_output=True, text=True, check=True)
        return proc.stdout.strip()

    def test_real_merge_of_external_contributor_pr_passes_check_commits(self):
        tmp = tempfile.TemporaryDirectory(prefix="merge-pr-")
        self.addCleanup(tmp.cleanup)
        repo = os.path.join(tmp.name, "repo")
        os.makedirs(repo)
        self._git(repo, "init", "-b", "main")
        with open(os.path.join(repo, "a.txt"), "w", encoding="utf-8") as fh:
            fh.write("base\n")
        self._git(repo, "add", "a.txt")
        self._git(repo, "commit", "-s", "-m", "base commit")
        base_sha = self._git(repo, "rev-parse", "HEAD")

        # External contributor PR commit without blackdragoon26 sign-off
        self._git(repo, "checkout", "-b", "pr-branch")
        with open(os.path.join(repo, "b.txt"), "w", encoding="utf-8") as fh:
            fh.write("contrib fix\n")
        self._git(repo, "add", "b.txt")
        self._git(repo, "commit", "-m", "contributor fix",
                  name="osamaPY", email="contrib@example.com")

        # Real --no-ff merge commit signed off by the repo owner
        self._git(repo, "checkout", "main")
        self._git(repo, "merge", "--no-ff", "--signoff", "-m",
                  "Merge pull request #58 from osamaPY/fix", "pr-branch")

        ex = admin.AdminExecutor(repo_root=repo, home=tmp.name)
        ex._check_commits(repo, base_sha)

    def test_external_pr_commit_with_ai_attribution_is_still_refused(self):
        tmp = tempfile.TemporaryDirectory(prefix="merge-pr-ai-")
        self.addCleanup(tmp.cleanup)
        repo = os.path.join(tmp.name, "repo")
        os.makedirs(repo)
        self._git(repo, "init", "-b", "main")
        with open(os.path.join(repo, "a.txt"), "w", encoding="utf-8") as fh:
            fh.write("base\n")
        self._git(repo, "add", "a.txt")
        self._git(repo, "commit", "-s", "-m", "base commit")
        base_sha = self._git(repo, "rev-parse", "HEAD")

        self._git(repo, "checkout", "-b", "pr-branch")
        with open(os.path.join(repo, "b.txt"), "w", encoding="utf-8") as fh:
            fh.write("contrib fix\n")
        self._git(repo, "add", "b.txt")
        self._git(repo, "commit", "-m",
                  "contributor fix\n\nCo-Authored-By: Claude <noreply@anthropic.com>",
                  name="osamaPY", email="contrib@example.com")

        self._git(repo, "checkout", "main")
        self._git(repo, "merge", "--no-ff", "--signoff", "-m",
                  "Merge pull request #99", "pr-branch")

        ex = admin.AdminExecutor(repo_root=repo, home=tmp.name)
        with self.assertRaises(admin.AdminDenied):
            ex._check_commits(repo, base_sha)

    def test_external_pr_commit_with_ai_author_or_committer_is_refused(self):
        for bad_name, bad_email in (
            ("Claude", "noreply@anthropic.com"),
            ("GitHub Copilot", "copilot@github.com"),
            ("Human Name", "user@openai.com"),
        ):
            with self.subTest(author=(bad_name, bad_email)):
                tmp = tempfile.TemporaryDirectory(prefix="merge-pr-ai-id-")
                self.addCleanup(tmp.cleanup)
                repo = os.path.join(tmp.name, "repo")
                os.makedirs(repo)
                self._git(repo, "init", "-b", "main")
                with open(os.path.join(repo, "a.txt"), "w", encoding="utf-8") as fh:
                    fh.write("base\n")
                self._git(repo, "add", "a.txt")
                self._git(repo, "commit", "-s", "-m", "base commit")
                base_sha = self._git(repo, "rev-parse", "HEAD")

                self._git(repo, "checkout", "-b", "pr-branch")
                with open(os.path.join(repo, "b.txt"), "w", encoding="utf-8") as fh:
                    fh.write("fix\n")
                self._git(repo, "add", "b.txt")
                self._git(repo, "commit", "-m", "clean message without trailers",
                          name=bad_name, email=bad_email)

                self._git(repo, "checkout", "main")
                self._git(repo, "merge", "--no-ff", "--signoff", "-m",
                          "Merge pull request #100", "pr-branch")

                ex = admin.AdminExecutor(repo_root=repo, home=tmp.name)
                with self.assertRaises(admin.AdminDenied):
                    ex._check_commits(repo, base_sha)


class BareCarriageReturnSecretTest(unittest.TestCase):
    """A secret after a bare ``\\r`` on an added line is refused end to end.

    ``subprocess``' own text mode reads with universal newlines, so a bare
    ``\\r`` in ``git diff`` stdout used to arrive as ``"\\n"``: the tail of the
    added line lost the ``"+"`` that marks it as added, and ``scan_diff`` never
    read it. The executor captures bytes and decodes them itself, so what the
    scan sees is the diff git actually printed. Everything here runs the real
    git and the real ``_subprocess``, in a temp repository.
    """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="bare-cr-")
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        self.repo = os.path.join(self.home, admin.PUSH_REPO)
        os.makedirs(self.repo)
        self.git("init", "-b", "main")
        self.git("config", "user.name", admin.COMMIT_NAME)
        self.git("config", "user.email", admin.COMMIT_EMAIL)
        with open(os.path.join(self.repo, "notes.md"), "w", encoding="utf-8") as fh:
            fh.write("base\n")
        self.git("add", "notes.md")
        self.git("commit", "-s", "-m", "base commit")
        self.base = self.head()

    def git(self, *args):
        return git(["-C", self.repo, *args], self.home)

    def head(self):
        return self.git("rev-parse", "HEAD").strip()

    def executor(self):
        """The real command runner, plus a privacy scan that finds nothing.

        The scan runs for real too, so the push below reaches the commit check
        the way a real one does -- and is refused there, before any bundle or
        ssh, which is what the last test asserts.
        """
        scan = os.path.join(self.home, "scan.sh")
        with open(scan, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/bash\necho \"0 hits\"\n")
        return admin.AdminExecutor(ops=FakeOps(), privacy_scan=scan,
                                   home=self.home, repo_root=self.repo)

    def commit_the_cr_secret(self):
        """One real commit adding a line shaped like ``prefix\\r<secret>``."""
        path = os.path.join(self.repo, "crlf.txt")
        with open(path, "wb") as fh:
            fh.write(("prefix\r" + FAKE_OPENAI_KEY + "\n").encode("utf-8"))
        self.git("add", "crlf.txt")
        self.git("commit", "-s", "-m", "carriage return notes")

    def test_the_diff_a_command_returns_keeps_the_carriage_return(self):
        self.commit_the_cr_secret()
        diff = self.executor()._local(
            ["git", "-C", self.repo, "diff", "%s..HEAD" % self.base]).stdout
        self.assertIn("+prefix\r" + FAKE_OPENAI_KEY, diff)
        self.assertNotIn("+prefix\n", diff)

    def test_check_commits_refuses_a_secret_after_a_bare_carriage_return(self):
        self.commit_the_cr_secret()
        with self.assertRaises(admin.AdminDenied) as caught:
            self.executor()._check_commits(self.repo, self.base)
        self.assertIn("secret-shaped", caught.exception.message)
        self.assertIn("crlf.txt", caught.exception.message)

    def test_push_refuses_the_commit_before_anything_is_bundled(self):
        self.commit_the_cr_secret()
        with self.assertRaises(admin.AdminDenied) as caught:
            self.executor().run_risky("push", {"base": self.base})
        self.assertIn("secret-shaped", caught.exception.message)
        self.assertIn("crlf.txt", caught.exception.message)

    def test_a_clean_added_line_still_passes_so_the_refusal_is_the_secret(self):
        with open(os.path.join(self.repo, "notes.md"), "a", encoding="utf-8") as fh:
            fh.write("more notes\n")
        self.git("add", "notes.md")
        self.git("commit", "-s", "-m", "more notes")
        self.executor()._check_commits(self.repo, self.base)


class PreflightNamesTheBusyRunnerTest(unittest.TestCase):
    """The real ops pre-flight names the runner it stood down for.

    The name is what the server records in the waiting marker and what the chat
    shows ("waiting for worker1"), so it must not have to be parsed back out of
    the message.
    """

    NAMES = ("vivobook", "worker1", "oracle-main")

    def ops(self, runners):
        ops = cockpit_server.QueueAdminOps(SimpleNamespace())
        ops._runners = lambda: [dict(runner) for runner in runners]
        return ops

    @staticmethod
    def runner(name, task_id="", online=True, health=None):
        return {"runner": name, "online": online,
                "health": {"ok": True} if health is None else health,
                "task_id": task_id}

    def test_three_healthy_idle_runners_pass(self):
        self.assertTrue(self.ops([self.runner(n) for n in self.NAMES]).preflight())

    def test_a_runner_still_running_a_task_is_named(self):
        runners = [self.runner(n) for n in self.NAMES]
        runners[1]["task_id"] = "t_busy"
        with self.assertRaises(cockpit_server.AdminError) as caught:
            self.ops(runners).preflight()
        self.assertEqual(caught.exception.status, 409)
        self.assertIn("worker1 still has task t_busy", caught.exception.message)
        self.assertEqual(caught.exception.waiting_for, ["worker1"])
        self.assertEqual(admin.blocking_runners(caught.exception), ["worker1"])

    def test_an_offline_or_unhealthy_runner_is_named_too(self):
        runners = [self.runner(n) for n in self.NAMES]
        runners[0]["online"] = False
        runners[2]["health"] = {}
        with self.assertRaises(cockpit_server.AdminError) as caught:
            self.ops(runners).preflight()
        self.assertEqual(caught.exception.waiting_for, ["vivobook", "oracle-main"])

    def test_a_message_only_error_still_names_the_runner(self):
        error = admin.AdminError(409, "pre-flight failed: worker1 still has "
                                      "task t_busy")
        self.assertEqual(admin.blocking_runners(error), ["worker1"])
        self.assertEqual(admin.blocking_runners(
            admin.AdminError(502, "the queue is unreachable")), [])


class ForkReviewBaseTest(unittest.TestCase):
    """A fork's ``origin/main`` is the user's own fork, often hundreds of
    commits behind ``upstream/main``.

    Auto-review used to merge-base against ``origin/main``, so the review of
    one job commit pulled in every upstream commit in between. The base is now
    the closest remote tracking ref, and ``upstream/main`` is it.
    """

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="admin-fork-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.repo = self.fork_checkout()
        self.stale = self.rev("origin/main")
        self.upstream = self.rev("upstream/main")
        self.store = admin.CodeReviewStore(
            os.path.join(self.root, "code-reviews.json"))

    # -- fixture -----------------------------------------------------------

    def rev(self, ref):
        return git(["rev-parse", ref], self.repo).strip()

    def commit(self, repo, name, body, message):
        path = os.path.join(repo, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(body)
        git(["add", name], repo)
        git(["-c", "user.name=Me", "-c", "user.email=me@e.invalid",
             "commit", "-q", "-m", message], repo)
        return git(["rev-parse", "HEAD"], repo).strip()

    def fork_checkout(self):
        """A checkout of the user's fork, with ``upstream`` fetched.

        ``origin.git`` is the fork (its ``main`` stays at the seed commit) and
        ``upstream.git`` is three commits further along, so
        ``refs/remotes/origin/main`` is stale while
        ``refs/remotes/upstream/main`` is current. One local commit is then
        made on top of ``upstream/main``, which is the job's own work.
        """
        seed = os.path.join(self.root, "seed")
        os.makedirs(seed)
        git(["init", "-q", "-b", "main"], seed)
        self.commit(seed, "app.py", "x = 1\n", "chore: seed")

        origin = os.path.join(self.root, "origin.git")
        upstream = os.path.join(self.root, "upstream.git")
        for bare in (origin, upstream):
            git(["clone", "-q", "--bare", seed, bare], self.root)

        pusher = os.path.join(self.root, "upstream-work")
        git(["clone", "-q", upstream, pusher], self.root)
        for index in (1, 2, 3):
            self.commit(pusher, "upstream%d.txt" % index, "u%d\n" % index,
                        "upstream change %d" % index)
        git(["push", "-q", "origin", "main"], pusher)

        repo = os.path.join(self.root, admin.PUSH_REPO)
        git(["clone", "-q", origin, repo], self.root)
        git(["remote", "add", "upstream", upstream], repo)
        git(["fetch", "-q", "upstream"], repo)
        git(["checkout", "-q", "-b", "job", "upstream/main"], repo)
        self.commit(repo, "job.py", "print('job')\n", "job work")
        return repo

    def executor(self, reviewer):
        return admin.AdminExecutor(
            ops=FakeOps(), home=self.root, repo_root=self.root,
            review_store=self.store, commit_reviewer=reviewer)

    def receipt_bases(self):
        with open(self.store.path, "r", encoding="utf-8") as handle:
            return [entry["base"] for entry in json.load(handle)["reviews"]]

    def single_commit_reviewer(self, prompts):
        """The real commit reviewer, its model call replaced by a recorder."""
        def run_cmd(argv, **kwargs):
            prompts.append(kwargs.get("input") or "")
            return SimpleNamespace(returncode=0, stderr="",
                                   stdout='{"verdict": "pass", "reason": ""}\n')
        return lambda **kwargs: admin_chat_reviewer(run_cmd=run_cmd, **kwargs)

    # -- the tests ---------------------------------------------------------

    def test_review_commit_bases_the_receipt_on_upstream_main(self):
        prompts = []
        reviewer = self.single_commit_reviewer(prompts)

        out = self.executor(reviewer)._review_commit(
            {"repo": admin.PUSH_REPO, "sha": "HEAD"})

        self.assertIn("review: pass", out)
        # The recorded base is upstream/main; basing the review on the stale
        # fork tip would have recorded that instead.
        self.assertEqual(self.receipt_bases(), [self.upstream])
        reviewed = "\n".join(prompts)
        self.assertIn("job.py", reviewed)
        self.assertNotIn("upstream1.txt", reviewed)

    def test_review_commit_ignores_a_pushed_feature_branch(self):
        first = self.rev("HEAD")
        git(["push", "-q", "origin", "HEAD:refs/heads/feature"], self.repo)
        git(["fetch", "-q", "origin"], self.repo)
        git(["update-ref", "refs/remotes/origin/x", first], self.repo)
        self.commit(self.repo, "later.py", "print('later')\n", "later work")
        prompts = []
        reviewer = self.single_commit_reviewer(prompts)

        out = self.executor(reviewer)._review_commit(
            {"repo": admin.PUSH_REPO, "sha": "HEAD"})

        self.assertIn("review: pass", out)
        # Basing the review on the pushed feature-branch commit would have
        # hidden the first commit from the reviewer and the receipt alike.
        self.assertEqual(self.receipt_bases(), [self.upstream])
        reviewed = "\n".join(prompts)
        self.assertIn("job.py", reviewed)
        self.assertIn("later.py", reviewed)

    def test_review_commit_collects_writers_only_from_upstream_onwards(self):
        head = self.rev("HEAD")
        self.store.record_writer(tree=self.rev("upstream/main^{tree}"),
                                 writer="claude/sonnet",
                                 commit=self.rev("upstream/main"))
        self.store.record_writer(tree=self.rev("HEAD^{tree}"),
                                 writer="vibe/mistral-large-4-0", commit=head)
        seen = {}

        def reviewer(**kwargs):
            seen.update(kwargs)
            return {"verdict": "pass", "reason": "", "reviewer": "gemini/neon"}

        self.executor(reviewer)._review_commit(
            {"repo": admin.PUSH_REPO, "sha": "HEAD"})

        # The writer of the job's own commit is known; the writer of an
        # upstream commit is not. Were the range still stale..HEAD, both would
        # be -- and the upstream writer could then be asked to review.
        self.assertIn("vibe/mistral-large-4-0", seen["extra_writers"])
        self.assertNotIn("claude/sonnet", seen["extra_writers"])

    def test_require_reviewed_range_bases_itself_on_upstream_main(self):
        head = self.rev("HEAD")
        tree = self.rev("HEAD^{tree}")
        self.store.record_pass(tree=tree, commit=head, base=self.upstream,
                               reviewer="claude/sonnet", repo=admin.PUSH_REPO,
                               source="admin-review")

        receipt = self.executor(None)._require_reviewed_range(
            self.repo, None, "HEAD")

        # A receipt whose base is upstream/main only satisfies a required base
        # that upstream descends from. Were the automatic base still the stale
        # origin/main, this receipt would be refused.
        self.assertEqual(str(receipt.get("base") or ""), self.upstream)

    def test_an_explicit_base_is_still_resolved_as_given(self):
        self.assertEqual(
            admin.resolve_commit_review_base(self.repo, self.rev("HEAD"),
                                             explicit_base="upstream/main"),
            self.upstream)
        self.assertEqual(
            admin.resolve_commit_review_base(self.repo, self.rev("HEAD"),
                                             explicit_base="origin/main"),
            self.stale)

    def test_a_pushed_feature_branch_is_not_the_required_base(self):
        first = self.rev("HEAD")
        git(["push", "-q", "origin", "HEAD:refs/heads/feature"], self.repo)
        git(["fetch", "-q", "origin"], self.repo)
        git(["update-ref", "refs/remotes/origin/x", first], self.repo)
        head = self.commit(self.repo, "later.py", "print('later')\n",
                           "later work")
        tree = self.rev("HEAD^{tree}")

        # The pushed feature-branch commit is never the required base.
        self.assertEqual(
            admin.resolve_commit_review_base(self.repo, head), self.upstream)

        # So a receipt that only covers what came after it -- a review based on
        # the feature-branch commit -- does not satisfy the range.
        self.store.record_pass(tree=tree, commit=head, base=first,
                               reviewer="claude/sonnet", repo=admin.PUSH_REPO,
                               source="admin-review")
        with self.assertRaises(admin.AdminDenied):
            self.executor(None)._require_reviewed_range(
                self.repo, None, "HEAD")

        # A receipt based on upstream/main covers both commits.
        self.store.record_pass(tree=tree, commit=head, base=self.upstream,
                               reviewer="claude/sonnet", repo=admin.PUSH_REPO,
                               source="admin-review")
        receipt = self.executor(None)._require_reviewed_range(
            self.repo, None, "HEAD")
        self.assertEqual(str(receipt.get("base") or ""), self.upstream)


def admin_chat_reviewer(run_cmd, **kwargs):
    """One real ``cross_model_review_commit`` call, its CLI faked."""
    return fleet_cockpit_chat.cross_model_review_commit(
        writer_role={"provider": "vibe", "model": "mistral-large-4-0"},
        run_cmd=run_cmd, max_chars=1000000, **kwargs)


if __name__ == "__main__":
    unittest.main()
