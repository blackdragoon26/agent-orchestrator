"""Stress tests for Phase 3 (Item 8): delete a project across every machine.

Exercises real git repos, SQLite QueueStore, QueueHTTPServer, CockpitHTTPServer,
CockpitClient, simulated multi-machine Runners (node-a, node-b, node-c),
offline-machine pending tombstones, unpushed commits & unsaved changes warnings,
shared-repo & user-folder safety boundaries, local runner worktree/active-task
protection, dismiss/retry recovery, recreated local projects, and the Fleet TUI
DeleteProjectScreen.
"""

import asyncio
import hashlib
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

import cockpit_server
import fleet_cockpit_client
import fleet_cockpit_store
import queue_server
import queue_store
import runner as runner_mod

try:
    import fleet_tui
except ImportError:
    fleet_tui = None


def _git(repo, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_AUTHOR_NAME"] = "Test User"
    env["GIT_AUTHOR_EMAIL"] = "test@example.com"
    env["GIT_COMMITTER_NAME"] = "Test User"
    env["GIT_COMMITTER_EMAIL"] = "test@example.com"
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, env=env, check=True,
    )
    return proc.stdout.strip()


def _init_repo_with_commit(path, filename="README.md", content="hello\n"):
    os.makedirs(path, exist_ok=True)
    _git(path, "init", "-b", "main")
    (Path(path) / filename).write_text(content, encoding="utf-8")
    _git(path, "add", filename)
    _git(path, "commit", "-m", "initial commit")
    return _git(path, "rev-parse", "HEAD")


def _init_bare_remote(path):
    os.makedirs(path, exist_ok=True)
    _git(path, "init", "--bare", "-b", "main")
    return str(path)


def _q_token_entry(token, role, runner=None):
    return (hashlib.sha256(token.encode("utf-8")).hexdigest(), role, runner)


def _c_token_entry(token, role):
    return (hashlib.sha256(token.encode("utf-8")).hexdigest(), role)


def _make_runner_instance(home, clone_dir, queue_url, token, projects=None,
                          projects_path=None,
                          allowed_remotes=("https://github.com/test/",)):
    class _Args:
        pass

    args = _Args()
    args.queue = queue_url
    args.token = token
    args.home = str(home)
    args.clone_dir = str(clone_dir)
    args.projects = projects or {}
    args.projects_path = str(projects_path) if projects_path else None
    args.allowed_remotes = list(allowed_remotes) if allowed_remotes is not None else None
    args.providers = ["vibe"]
    args.adapters = {}
    args.reviews = {}
    args.arch = "arm64"
    args.tags = []
    args.opt_in_tags = []
    args.roles = None
    args.idle = 0.05
    args.pool = 1
    args.heartbeat = 30.0
    return runner_mod.Runner(args)


class _Harness:
    """Real QueueHTTPServer + real CockpitHTTPServer wired together in-process."""

    def __init__(self, tmpdir):
        self.tmp = Path(tmpdir)
        self.now = 1_700_000_000.0
        self.queue_db = str(self.tmp / "queue.db")
        self.qstore = queue_store.QueueStore(self.queue_db, clock=lambda: self.now)

        self.submit_tok = "tok-submit-1"
        self.actions_tok = "tok-actions-1"
        self.chat_tok = "tok-chat-1"
        self.local_host = cockpit_server.fleet_cockpit_chat.local_machine() or "local-host"
        self.runner_tokens = {
            "node-a": "tok-runner-a",
            "node-b": "tok-runner-b",
            "node-c": "tok-runner-c",
            self.local_host: "tok-runner-local",
        }
        q_entries = [
            _q_token_entry(self.submit_tok, "submit"),
            _q_token_entry(self.actions_tok, "actions"),
        ] + [
            _q_token_entry(tok, "runner", name)
            for name, tok in self.runner_tokens.items()
        ]
        self.qserver = queue_server.QueueHTTPServer(
            ("127.0.0.1", 0), queue_server.Handler, self.qstore, q_entries,
            300.0, 10.0, 30.0,
        )
        self.qthread = threading.Thread(target=self.qserver.serve_forever, daemon=True)
        self.qthread.start()
        self.queue_url = "http://127.0.0.1:%d" % self.qserver.server_address[1]

        self.cockpit_home = self.tmp / "cockpit_home"
        self.cockpit_home.mkdir()
        self.projects_root = self.tmp / "fleet-projects"
        self.projects_root.mkdir()
        self.runner_projects_file = self.tmp / "local-runner-projects.json"
        self.runner_projects_file.write_text(json.dumps({"projects": []}), encoding="utf-8")
        os.chmod(self.runner_projects_file, 0o600)

        self.cstore = fleet_cockpit_store.CockpitStore(str(self.cockpit_home))
        self.qactions = cockpit_server.QueueActions(
            self.queue_url, self.actions_tok, submit_token=self.submit_tok,
        )
        self.qreg = cockpit_server.QueueRegistrar(self.queue_url, self.submit_tok)
        self.state = cockpit_server.CockpitState(
            store=self.cstore,
            vibe=None,
            projects_root=str(self.projects_root),
            turns_dir=str(self.cockpit_home / "turns"),
            allowed_prefixes=("https://github.com/test/",),
            runner_projects=str(self.runner_projects_file),
            queue=self.qreg,
            queue_actions=self.qactions,
            git_identity=("Test User", "test@example.com"),
            ai_home=str(self.cockpit_home),
        )
        c_entries = [
            _c_token_entry(self.chat_tok, "chat"),
            _c_token_entry(self.actions_tok, "actions"),
        ]
        self.cserver = cockpit_server.CockpitHTTPServer(
            ("127.0.0.1", 0), cockpit_server.Handler, self.state, c_entries,
            10.0, 30.0,
        )
        self.cthread = threading.Thread(target=self.cserver.serve_forever, daemon=True)
        self.cthread.start()
        self.cockpit_url = "http://127.0.0.1:%d" % self.cserver.server_address[1]
        self.chat_tok_file = self.tmp / "chat.token"
        self.chat_tok_file.write_text(self.chat_tok + "\n", encoding="utf-8")
        os.chmod(self.chat_tok_file, 0o600)
        self.client = fleet_cockpit_client.CockpitClient(
            self.cockpit_url, str(self.chat_tok_file),
        )

    def close(self):
        self.cserver.shutdown()
        self.cserver.server_close()
        self.qserver.shutdown()
        self.qserver.server_close()

    def register_runner_heartbeat(self, name, online=True, providers=None,
                                  roles=None):
        saved = self.now
        if not online:
            self.now = saved - 600.0
        advertise = {}
        if providers is not None:
            advertise["providers"] = list(providers)
        if roles is not None:
            advertise["roles"] = list(roles)
        self.qstore.report_health(name, {"ok": True}, **advertise)
        self.now = saved

    def make_runner(self, name, projects=None, projects_path=None):
        rhome = self.tmp / ("runner_" + name)
        cdir = rhome / "clones"
        rhome.mkdir(parents=True, exist_ok=True)
        cdir.mkdir(parents=True, exist_ok=True)
        r = _make_runner_instance(
            rhome, cdir, self.queue_url, self.runner_tokens[name],
            projects=projects, projects_path=projects_path,
        )
        r.clone_fn = lambda url, tmpdir: os.makedirs(tmpdir, exist_ok=True)
        return r, rhome, cdir


class TestDeleteProjectEndToEnd(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.h = _Harness(self._td.name)

    def tearDown(self):
        self.h.close()
        self._td.cleanup()

    def test_end_to_end_three_machines_with_offline_node_and_warnings(self):
        # 1. Bare remote (simulates GitHub -- MUST NEVER be touched).
        bare_remote = _init_bare_remote(self.h.tmp / "github_remote" / "throwaway.git")

        # 2. Cockpit fleet-owned clone under projects_root/throwaway with
        #    unpushed commits + unsaved changes.
        repo_path = self.h.projects_root / "throwaway"
        head_sha = _init_repo_with_commit(repo_path)
        _git(repo_path, "remote", "add", "origin", bare_remote)
        _git(repo_path, "push", "-u", "origin", "main")
        (repo_path / "a.txt").write_text("v1\n", encoding="utf-8")
        _git(repo_path, "add", "a.txt")
        _git(repo_path, "commit", "-m", "unpushed one")
        (repo_path / "b.txt").write_text("v2\n", encoding="utf-8")
        _git(repo_path, "add", "b.txt")
        _git(repo_path, "commit", "-m", "unpushed two")
        (repo_path / "README.md").write_text("dirty edit\n", encoding="utf-8")
        (repo_path / "scratch.tmp").write_text("untracked\n", encoding="utf-8")

        self.h.cstore.add_project(
            "throwaway", str(repo_path), "https://github.com/test/throwaway", "remote",
            fleet_owned=True,
        )
        cockpit_server.append_runner_project(
            str(self.h.runner_projects_file), "throwaway", str(repo_path),
        )
        self.h.qstore.register_project("throwaway", "https://github.com/test/throwaway")

        conv = self.h.cstore.create_conversation("throwaway", "sess-throwaway-1")
        self.h.cstore.append_message(conv["id"], "user", "hello throwaway")
        transcript_path = self.h.cstore.transcript_path(conv["id"])
        self.assertTrue(os.path.exists(transcript_path))

        # A settings save that names vibe needs a runner that can serve it: the
        # queue must already know one online, advertising vibe.
        self.h.register_runner_heartbeat(
            "node-a", online=True, providers=["vibe"], roles=["work", "review"])
        self.h.state.update_ai_settings({
            "scope": "project",
            "project": "throwaway",
            "roles": {"worker": {"provider": "vibe", "model": "deepseek-v4-1-flash-1017", "effort": "high"}},
        })
        self.assertIn("throwaway", self.h.state.ai_settings()["projects"])

        # Add a running task on remote node-a and a queued task
        t_run = self.h.qstore.submit(
            "throwaway", head_sha, "running work", "README.md", "true",
            short_name="throwaway: build",
        )
        self.h.qstore.lease_work("node-a", ["vibe"], projects={"throwaway": ["work"]})
        t_queued = self.h.qstore.submit(
            "throwaway", head_sha, "queued work", "README.md", "true",
            short_name="throwaway: test",
        )

        # Register 3 runners: node-a & node-b online, node-c OFFLINE.
        self.h.register_runner_heartbeat("node-a", online=True)
        self.h.register_runner_heartbeat("node-b", online=True)
        self.h.register_runner_heartbeat("node-c", online=False)

        runners = {}
        for mname in ("node-a", "node-b", "node-c"):
            r, rhome, cdir = self.h.make_runner(mname)
            clone_dir = cdir / "throwaway"
            _init_repo_with_commit(clone_dir)
            r._auto_projects["throwaway"] = {
                "path": str(clone_dir),
                "url": "https://github.com/test/throwaway",
                "roles": ["work", "review"],
            }
            r._save_auto_projects()
            r.projects = dict(r._auto_projects)
            wt = rhome / "work" / "wt-throwaway"
            wt.mkdir(parents=True)
            (wt / ".git").write_text("gitdir: %s/.git/worktrees/wt1\n" % os.path.realpath(clone_dir))
            wt_other = rhome / "work" / "wt-other"
            wt_other.mkdir(parents=True)
            (wt_other / ".git").write_text("gitdir: /somewhere/else/.git/worktrees/o1\n")

            att = rhome / "attempts" / "att-throwaway"
            att.mkdir(parents=True)
            (att / "spec.json").write_text(json.dumps({"project": "throwaway"}))
            att_other = rhome / "attempts" / "att-other"
            att_other.mkdir(parents=True)
            (att_other / "spec.json").write_text(json.dumps({"project": "otherproj"}))
            runners[mname] = (r, rhome, cdir, clone_dir, wt, wt_other, att, att_other)

        # 3. Preview deletion via CockpitClient
        preview = self.h.client.preview_delete_project("throwaway")
        self.assertEqual(preview["project"], "throwaway")
        self.assertEqual(len(preview["will_delete"]["folders"]), 1)
        self.assertEqual(preview["will_delete"]["conversations"], 1)
        self.assertTrue(preview["will_delete"]["settings"])
        self.assertEqual(preview["warnings"]["unpushed_commits"][0]["count"], 2)
        self.assertEqual(preview["warnings"]["unsaved_changes"][0]["count"], 2)
        self.assertEqual(len(preview["warnings"]["running_tasks"]), 1)
        self.assertEqual(len(preview["warnings"]["queued_tasks"]), 1)
        m_by_name = {m["machine"]: m for m in preview["machines"]}
        self.assertTrue(m_by_name["node-a"]["online"])
        self.assertTrue(m_by_name["node-b"]["online"])
        self.assertFalse(m_by_name["node-c"]["online"])

        # 4. Wrong confirmation name is refused (nothing deleted!)
        with self.assertRaises(fleet_cockpit_client.CockpitError) as ctx:
            self.h.client.delete_project("throwaway", "wrong-name")
        self.assertEqual(ctx.exception.status, 400)
        self.assertTrue(repo_path.exists())

        # 5. Confirm with exact project name + verify turn_dir cleanup
        turn_dir = Path(self.h.state.turns_dir) / conv["id"] / "1"
        turn_dir.mkdir(parents=True, exist_ok=True)
        (turn_dir / "out.txt").write_text("turn output\n", encoding="utf-8")

        result = self.h.client.delete_project("throwaway", "throwaway")
        self.assertTrue(result["deleted"])
        del_id = result["deletion"]["id"]

        self.assertFalse(repo_path.exists())
        self.assertNotIn("throwaway", [p["name"] for p in self.h.cstore.list_projects()])
        self.assertEqual(self.h.cstore.list_conversations("throwaway"), [])
        self.assertFalse(os.path.exists(transcript_path))
        self.assertFalse((Path(self.h.state.turns_dir) / conv["id"]).exists())
        self.assertNotIn("throwaway", self.h.state.ai_settings()["projects"])
        rp_doc = json.loads(self.h.runner_projects_file.read_text(encoding="utf-8"))
        self.assertEqual(rp_doc["projects"], [])

        # Queue registry empty, queued cancelled, running cancel_requested
        self.assertEqual(self.h.qstore.list_projects(), [])
        self.assertEqual(self.h.qstore.get_task(t_queued)["status"], "cancelled")
        self.assertTrue(self.h.qstore.get_task(t_run)["cancel_requested"])
        with self.assertRaises(ValueError):
            self.h.qstore.requeue(t_queued)
        with self.assertRaises(ValueError):
            self.h.qstore.submit("throwaway", head_sha, "new work", "README.md", "true")
        with self.assertRaises(queue_store.ProjectConflict):
            self.h.qstore.register_project("throwaway", "https://github.com/test/throwaway")

        # Bare remote untouched
        self.assertTrue(os.path.isdir(bare_remote))
        self.assertEqual(_git(bare_remote, "rev-parse", "refs/heads/main"), head_sha)

        # 6. Online runners (node-a, node-b) poll lease -> get
        #    X-Fleet-Pending-Deletions: 1 -> immediately delete & ACK!
        for mname in ("node-a", "node-b"):
            r, rhome, cdir, clone_dir, wt, wt_other, att, att_other = runners[mname]
            r.lease()
            self.assertFalse(clone_dir.exists(), "%s clone should be gone" % mname)
            self.assertFalse(wt.exists(), "%s worktree should be gone" % mname)
            self.assertFalse(att.exists(), "%s attempt dir should be gone" % mname)
            self.assertTrue(wt_other.exists(), "%s unrelated worktree kept" % mname)
            self.assertTrue(att_other.exists(), "%s unrelated attempt dir kept" % mname)
            self.assertNotIn("throwaway", r.projects)

        deletions = self.h.client.project_deletions()
        entry = next(d for d in deletions if d["id"] == del_id)
        self.assertEqual(entry["machines"]["node-a"]["status"], "done")
        self.assertEqual(entry["machines"]["node-b"]["status"], "done")
        self.assertEqual(entry["machines"]["node-c"]["status"], "pending")

        # 7. Offline node-c comes back online later and runs sync_projects() ->
        #    deletes its copy, NEVER re-clones, and ACKs done!
        r_c, _rh, _cd, clone_c, wt_c, wt_other_c, att_c, att_other_c = runners["node-c"]
        cloned_urls = []
        r_c.clone_fn = lambda url, tmpdir: cloned_urls.append(url)
        r_c.sync_projects()
        self.assertEqual(cloned_urls, [])
        self.assertFalse(clone_c.exists())
        self.assertFalse(wt_c.exists())
        self.assertFalse(att_c.exists())
        self.assertTrue(wt_other_c.exists())
        self.assertTrue(att_other_c.exists())

        deletions_after = self.h.client.project_deletions()
        entry_after = next(d for d in deletions_after if d["id"] == del_id)
        self.assertEqual(entry_after["machines"]["node-c"]["status"], "done")

    def test_local_runner_pointing_at_cockpit_folder_protects_active_task_and_cleans_worktree(self):
        # Local runner uses cockpit's own projects_root/<name> via projects_path.
        repo_path = self.h.projects_root / "localshared"
        head_sha = _init_repo_with_commit(repo_path)
        self.h.cstore.add_project(
            "localshared", str(repo_path), "https://github.com/test/localshared", "remote",
            fleet_owned=True,
        )
        cockpit_server.append_runner_project(
            str(self.h.runner_projects_file), "localshared", str(repo_path),
        )
        self.h.qstore.register_project("localshared", "https://github.com/test/localshared")
        self.h.register_runner_heartbeat(self.h.local_host, online=True)

        # Build local runner pointing at runner_projects_file and create a
        # real worktree pointing into projects_root/localshared/.git/worktrees
        r_local, rhome, _cdir = self.h.make_runner(
            self.h.local_host, projects_path=self.h.runner_projects_file,
        )
        r_local.reload_projects()
        wt = rhome / "work" / "wt-local-1"
        wt.mkdir(parents=True)
        (wt / ".git").write_text("gitdir: %s/.git/worktrees/wt-local-1\n" % os.path.realpath(repo_path))

        # Lease an active task on the local runner -> cockpit MUST refuse 409!
        tid = self.h.qstore.submit(
            "localshared", head_sha, "active local work", "README.md", "true",
            short_name="localshared: active",
        )
        lease = self.h.qstore.lease_work(
            self.h.local_host, ["vibe"], projects={"localshared": ["work"]},
        )
        with self.assertRaises(fleet_cockpit_client.CockpitError) as ctx:
            self.h.client.delete_project("localshared", "localshared")
        self.assertEqual(ctx.exception.status, 409)
        self.assertTrue(repo_path.exists())

        # Finish the local runner's attempt, then delete succeeds!
        self.h.qstore.complete_work(
            lease["attempt_id"], self.h.local_host, exit_code=1, patch=b"",
        )
        result = self.h.client.delete_project("localshared", "localshared")
        self.assertTrue(result["deleted"])
        self.assertFalse(repo_path.exists())
        # Cockpit ALREADY removed localshared from runner_projects_file!
        # Simulate a brand-new restarted local runner calling reload_projects()
        # and then lease(): it MUST still find and delete wt-local-1!
        r_restarted, _, _ = self.h.make_runner(
            self.h.local_host, projects_path=self.h.runner_projects_file,
        )
        r_restarted.lease()
        self.assertFalse(wt.exists(), "worktree for cockpit folder must be deleted even after reload & restart")
        entry = self.h.qstore.get_project_deletion(result["deletion"]["id"])
        self.assertEqual(entry["machines"][self.h.local_host]["status"], "done")

    def test_recreated_local_project_can_requeue_and_runner_reloads_without_restart(self):
        repo_path = self.h.projects_root / "reborn"
        head1 = _init_repo_with_commit(repo_path)
        self.h.cstore.add_project("reborn", str(repo_path), None, "local", fleet_owned=True)
        cockpit_server.append_runner_project(
            str(self.h.runner_projects_file), "reborn", str(repo_path),
        )
        self.h.register_runner_heartbeat(self.h.local_host, online=True)
        r_local, _rh, _cd = self.h.make_runner(
            self.h.local_host, projects_path=self.h.runner_projects_file,
        )
        r_local.reload_projects()
        self.assertIn("reborn", r_local.projects)

        # Delete reborn and let local runner ACK done
        self.h.client.delete_project("reborn", "reborn")
        r_local.lease()
        self.assertNotIn("reborn", r_local.projects)

        # Advance clock and recreate local project "reborn"
        self.h.now += 10.0
        head2 = _init_repo_with_commit(repo_path, filename="v2.txt", content="reborn\n")
        self.h.cstore.add_project("reborn", str(repo_path), None, "local", fleet_owned=True)
        cockpit_server.append_runner_project(
            str(self.h.runner_projects_file), "reborn", str(repo_path),
        )
        # Running runner reloads projects_path and picks up recreated local project!
        r_local.reload_projects()
        self.assertIn("reborn", r_local.projects)

        # Submit a new task on recreated local project, cancel it, and requeue it!
        t_new = self.h.qstore.submit("reborn", head2, "new task", "v2.txt", "true")
        self.h.qstore.cancel(t_new)
        self.h.qstore.requeue(t_new)
        self.assertEqual(self.h.qstore.get_task(t_new)["status"], "queued")

    def test_dismiss_retired_machine_and_retry_local_error(self):
        repo_path = self.h.projects_root / "stuckproj"
        _init_repo_with_commit(repo_path)
        self.h.cstore.add_project(
            "stuckproj", str(repo_path), "https://github.com/test/stuckproj", "remote",
            fleet_owned=True,
        )
        self.h.qstore.register_project("stuckproj", "https://github.com/test/stuckproj")
        self.h.register_runner_heartbeat("node-c", online=False)
        self.h.register_runner_heartbeat(self.h.local_host, online=True)

        # Simulate local rmtree failing on first delete
        orig_rmtree = cockpit_server.shutil.rmtree

        def _boom(path, *a, **kw):
            if os.path.realpath(str(path)) == os.path.realpath(str(repo_path)):
                raise OSError("temporary lock")
            return orig_rmtree(path, *a, **kw)

        cockpit_server.shutil.rmtree = _boom
        try:
            result = self.h.client.delete_project("stuckproj", "stuckproj")
        finally:
            cockpit_server.shutil.rmtree = orig_rmtree

        del_id = result["deletion"]["id"]
        cockpit_key = self.h.local_host + "-cockpit"
        self.assertEqual(result["deletion"]["machines"][cockpit_key]["status"], "error")
        self.assertTrue(repo_path.exists())

        # Retry local cockpit cleanup via dismiss endpoint with action="retry"!
        retried = self.h.client.dismiss_project_deletion(del_id, cockpit_key, action="retry")
        self.assertEqual(retried["deletion"]["machines"][cockpit_key]["status"], "done")
        self.assertFalse(repo_path.exists())

        # Dismiss retired offline node-c AND local runner -> unblocks re-register!
        self.h.client.dismiss_project_deletion(del_id, "node-c", action="dismiss")
        self.h.client.dismiss_project_deletion(del_id, self.h.local_host, action="dismiss")
        # Now re-registering "stuckproj" succeeds cleanly!
        proj, created = self.h.qstore.register_project(
            "stuckproj", "https://github.com/test/stuckproj",
        )
        self.assertTrue(created)
        self.assertEqual(proj["name"], "stuckproj")

    def test_safety_never_deletes_agent_orchestrator(self):
        ao_path = self.h.projects_root / "agent-orchestrator"
        _init_repo_with_commit(ao_path)
        self.h.cstore.add_project(
            "agent-orchestrator", str(ao_path),
            "https://github.com/test/agent-orchestrator", "remote",
        )
        with self.assertRaises(fleet_cockpit_client.CockpitError) as ctx:
            self.h.client.preview_delete_project("agent-orchestrator")
        self.assertEqual(ctx.exception.status, 400)
        with self.assertRaises(fleet_cockpit_client.CockpitError) as ctx2:
            self.h.client.delete_project("agent-orchestrator", "agent-orchestrator")
        self.assertEqual(ctx2.exception.status, 400)
        with self.assertRaises(ValueError):
            self.h.qstore.delete_project("agent-orchestrator")
        with self.assertRaises(ValueError):
            self.h.cstore.delete_project("agent-orchestrator")
        self.assertTrue(ao_path.exists())

    def test_safety_keeps_shared_repo_used_by_another_project(self):
        shared_path = self.h.projects_root / "shared-lib"
        alpha_only_path = self.h.projects_root / "alpha-only"
        _init_repo_with_commit(shared_path)
        _init_repo_with_commit(alpha_only_path)

        self.h.cstore.add_project(
            "alpha", str(alpha_only_path), "https://github.com/test/alpha-only", "remote",
            repos=[
                {"name": "alpha-only", "path": str(alpha_only_path),
                 "url": "https://github.com/test/alpha-only",
                 "origin": "https://github.com/test/alpha-only", "upstream": None,
                 "fleet_owned": True},
                {"name": "shared-lib", "path": str(shared_path),
                 "url": "https://github.com/test/shared-lib",
                 "origin": "https://github.com/test/shared-lib", "upstream": None,
                 "fleet_owned": True},
            ],
            fleet_owned=True,
        )
        self.h.cstore.add_project(
            "beta", str(shared_path), "https://github.com/test/shared-lib", "remote",
            repos=[
                {"name": "shared-lib", "path": str(shared_path),
                 "url": "https://github.com/test/shared-lib",
                 "origin": "https://github.com/test/shared-lib", "upstream": None,
                 "fleet_owned": True},
            ],
            fleet_owned=True,
        )
        self.h.qstore.register_project("alpha-only", "https://github.com/test/alpha-only")
        self.h.qstore.register_project("shared-lib", "https://github.com/test/shared-lib")

        self.h.register_runner_heartbeat("node-a", online=True)
        r, _rh, cdir = self.h.make_runner("node-a")
        r_shared = cdir / "shared-lib"
        r_alpha = cdir / "alpha-only"
        _init_repo_with_commit(r_shared)
        _init_repo_with_commit(r_alpha)
        r._auto_projects = {
            "shared-lib": {"path": str(r_shared), "url": "https://github.com/test/shared-lib", "roles": ["work"]},
            "alpha-only": {"path": str(r_alpha), "url": "https://github.com/test/alpha-only", "roles": ["work"]},
        }
        r._save_auto_projects()
        r.projects = dict(r._auto_projects)

        preview = self.h.client.preview_delete_project("alpha")
        kept_names = [k["name"] for k in preview["will_keep"]["folders"]]
        del_names = [f["name"] for f in preview["will_delete"]["folders"]]
        self.assertIn("shared-lib", kept_names)
        self.assertIn("alpha-only", del_names)

        result = self.h.client.delete_project("alpha", "alpha")
        self.assertTrue(result["deleted"])
        self.assertFalse(alpha_only_path.exists())
        self.assertTrue(shared_path.exists())
        q_names = [p["name"] for p in self.h.qstore.list_projects()]
        self.assertIn("shared-lib", q_names)
        self.assertNotIn("alpha-only", q_names)

        r.sync_projects()
        self.assertFalse(r_alpha.exists())
        self.assertTrue(r_shared.exists())

    def test_safety_never_deletes_user_owned_folder_or_follows_symlink(self):
        user_dir = self.h.tmp / "my_own_folder" / "precious"
        _init_repo_with_commit(user_dir, filename="important.txt", content="do not lose\n")

        self.h.cstore.add_project("myproj", str(user_dir), None, "local")
        preview = self.h.client.preview_delete_project("myproj")
        self.assertEqual(preview["will_delete"]["folders"], [])
        self.assertEqual(preview["will_keep"]["folders"][0]["name"], "myproj")
        self.h.client.delete_project("myproj", "myproj")
        self.assertTrue((user_dir / "important.txt").exists())

        sym_cockpit = self.h.projects_root / "sneaky"
        os.symlink(str(user_dir), str(sym_cockpit))
        self.h.cstore.add_project("sneaky", str(sym_cockpit), None, "local")

        self.h.register_runner_heartbeat("node-a", online=True)
        r, _rh, cdir = self.h.make_runner("node-a")
        sym_runner = cdir / "sneaky"
        os.symlink(str(user_dir), str(sym_runner))
        r.projects["sneaky"] = {"path": str(sym_runner), "roles": ["work"]}

        preview2 = self.h.client.preview_delete_project("sneaky")
        self.assertEqual(preview2["will_delete"]["folders"], [])
        self.h.client.delete_project("sneaky", "sneaky")
        r.sync_projects()
        self.assertTrue((user_dir / "important.txt").exists())
        self.assertEqual((user_dir / "important.txt").read_text(encoding="utf-8"), "do not lose\n")

    def test_local_only_project_lists_unpushed_commits_with_no_remote(self):
        local_repo = self.h.projects_root / "localonly"
        _init_repo_with_commit(local_repo)
        self.h.cstore.add_project("localonly", str(local_repo), None, "local", fleet_owned=True)
        preview = self.h.client.preview_delete_project("localonly")
        self.assertEqual(len(preview["warnings"]["unpushed_commits"]), 1)
        self.assertTrue(preview["warnings"]["unpushed_commits"][0]["no_remote"])
        self.assertEqual(preview["warnings"]["unpushed_commits"][0]["count"], 1)

    def test_prefix_named_project_does_not_delete_sibling_worktree(self):
        self.h.register_runner_heartbeat("node-a", online=True)
        r, rhome, cdir = self.h.make_runner("node-a")
        app_clone = cdir / "app"
        app_web_clone = cdir / "app-web"
        _init_repo_with_commit(app_clone)
        _init_repo_with_commit(app_web_clone)
        r._auto_projects = {
            "app": {"path": str(app_clone), "url": "https://github.com/test/app", "roles": ["work"]},
            "app-web": {"path": str(app_web_clone), "url": "https://github.com/test/app-web", "roles": ["work"]},
        }
        r._save_auto_projects()
        r.projects = dict(r._auto_projects)

        wt_app = rhome / "work" / "wt-app"
        wt_app.mkdir(parents=True)
        (wt_app / ".git").write_text("gitdir: %s/.git/worktrees/w1\n" % os.path.realpath(app_clone))
        wt_web = rhome / "work" / "wt-app-web"
        wt_web.mkdir(parents=True)
        (wt_web / ".git").write_text("gitdir: %s/.git/worktrees/w2\n" % os.path.realpath(app_web_clone))

        self.h.qstore.delete_project("app", repo_names=["app"], machines=["node-a"])
        r.sync_projects()
        self.assertFalse(app_clone.exists())
        self.assertFalse(wt_app.exists())
        self.assertTrue(app_web_clone.exists())
        self.assertTrue(wt_web.exists())

    def test_runner_defers_deletion_while_attempt_is_active(self):
        self.h.register_runner_heartbeat("node-a", online=True)
        r, rhome, cdir = self.h.make_runner("node-a")
        clone_dir = cdir / "busyproj"
        _init_repo_with_commit(clone_dir)
        r._auto_projects["busyproj"] = {
            "path": str(clone_dir), "url": "https://github.com/test/busyproj", "roles": ["work"],
        }
        r._save_auto_projects()
        r.projects = dict(r._auto_projects)
        del_doc = self.h.qstore.delete_project("busyproj", repo_names=["busyproj"], machines=["node-a"])

        r._active_projects["worker_active1"] = "busyproj"
        r.sync_projects()
        self.assertTrue(clone_dir.exists())
        self.assertEqual(
            self.h.qstore.get_project_deletion(del_doc["id"])["machines"]["node-a"]["status"],
            "pending",
        )
        r._active_projects.pop("worker_active1", None)
        r._last_sync = None
        r.sync_projects()
        self.assertFalse(clone_dir.exists())
        self.assertEqual(
            self.h.qstore.get_project_deletion(del_doc["id"])["machines"]["node-a"]["status"],
            "done",
        )

    def test_delete_refuses_while_chat_turn_stays_live_and_blocks_new_chats(self):
        repo_path = self.h.projects_root / "chatbusy"
        _init_repo_with_commit(repo_path)
        self.h.cstore.add_project("chatbusy", str(repo_path), None, "local", fleet_owned=True)
        conv = self.h.cstore.create_conversation("chatbusy", "sess-live-1")
        self.h.state.active_turns.start(conv["id"], role="chat")
        with self.assertRaises(cockpit_server.HttpError) as ctx:
            cockpit_server.delete_project_everywhere(
                self.h.state, "chatbusy", "chatbusy", stop_wait_seconds=0.1,
            )
        self.assertEqual(ctx.exception.status, 409)
        self.assertTrue(repo_path.exists())
        self.h.state.active_turns.finish(conv["id"])

        # While marked deleting, creating a conversation is rejected with 409
        self.h.state.mark_deleting_project("chatbusy")
        try:
            with self.assertRaises(fleet_cockpit_client.CockpitError) as ctx2:
                self.h.client.create_conversation("chatbusy", None)
            self.assertEqual(ctx2.exception.status, 409)
        finally:
            self.h.state.unmark_deleting_project("chatbusy")

    def test_project_name_used_as_another_projects_repo_is_kept(self):
        alpha_own = self.h.projects_root / "alpha-own"
        alpha_shared = self.h.projects_root / "alpha"
        _init_repo_with_commit(alpha_own)
        _init_repo_with_commit(alpha_shared)
        self.h.cstore.add_project(
            "alpha", str(alpha_own), "https://github.com/test/alpha-own", "remote",
            repos=[{"name": "alpha-own", "path": str(alpha_own),
                    "url": "https://github.com/test/alpha-own",
                    "origin": "https://github.com/test/alpha-own", "upstream": None,
                    "fleet_owned": True}],
            fleet_owned=True,
        )
        self.h.cstore.add_project(
            "beta", str(alpha_shared), "https://github.com/test/alpha", "remote",
            repos=[{"name": "alpha", "path": str(alpha_shared),
                    "url": "https://github.com/test/alpha",
                    "origin": "https://github.com/test/alpha", "upstream": None,
                    "fleet_owned": True}],
            fleet_owned=True,
        )
        self.h.qstore.register_project("alpha-own", "https://github.com/test/alpha-own")
        self.h.qstore.register_project("alpha", "https://github.com/test/alpha")

        self.h.client.delete_project("alpha", "alpha")
        self.assertFalse(alpha_own.exists())
        self.assertTrue(alpha_shared.exists())
        q_names = [p["name"] for p in self.h.qstore.list_projects()]
        self.assertIn("alpha", q_names)
        self.assertNotIn("alpha-own", q_names)

    def test_user_created_local_folder_inside_projects_root_is_kept(self):
        hand_folder = self.h.projects_root / "handcrafted"
        _init_repo_with_commit(hand_folder, filename="mine.txt", content="user work\n")
        self.h.cstore.add_project("handcrafted", str(hand_folder), None, "local")
        preview = self.h.client.preview_delete_project("handcrafted")
        self.assertEqual(preview["will_delete"]["folders"], [])
        self.assertEqual(preview["will_keep"]["folders"][0]["name"], "handcrafted")
        result = self.h.client.delete_project("handcrafted", "handcrafted")
        self.assertTrue((hand_folder / "mine.txt").exists())
        # Calling retry on a kept/done deletion MUST be refused (400) and MUST
        # NEVER touch the user's kept folder!
        del_id = result["deletion"]["id"]
        with self.assertRaises(fleet_cockpit_client.CockpitError) as ctx:
            self.h.client.dismiss_project_deletion(
                del_id, self.h.local_host, action="retry",
            )
        self.assertEqual(ctx.exception.status, 400)
        self.assertTrue((hand_folder / "mine.txt").exists())

        # Even if a runner's clone_dir IS projects_root, the runner must NEVER
        # delete a folder it did not auto-clone!
        self.h.register_runner_heartbeat("node-a", online=True)
        r_same = _make_runner_instance(
            self.h.tmp / "runner_same_dir", self.h.projects_root,
            self.h.queue_url, self.h.runner_tokens["node-a"],
        )
        self.h.qstore.delete_project("handcrafted", repo_names=["handcrafted"], machines=["node-a"])
        r_same.sync_projects()
        self.assertTrue((hand_folder / "mine.txt").exists())

    def test_retry_after_recreating_project_with_same_name_preserves_new_folder(self):
        repo_path = self.h.projects_root / "recreated"
        _init_repo_with_commit(repo_path, filename="old.txt", content="old\n")
        self.h.cstore.add_project(
            "recreated", str(repo_path), "https://github.com/test/recreated", "remote",
            fleet_owned=True,
        )
        self.h.register_runner_heartbeat(self.h.local_host, online=True)
        orig_rmtree = cockpit_server.shutil.rmtree

        def _boom(path, *a, **kw):
            if os.path.realpath(str(path)) == os.path.realpath(str(repo_path)):
                raise OSError("locked")
            return orig_rmtree(path, *a, **kw)

        cockpit_server.shutil.rmtree = _boom
        try:
            res = self.h.client.delete_project("recreated", "recreated")
        finally:
            cockpit_server.shutil.rmtree = orig_rmtree
        del_id = res["deletion"]["id"]
        cockpit_key = self.h.local_host + "-cockpit"
        self.assertEqual(res["deletion"]["machines"][cockpit_key]["status"], "error")

        # Operator removes old folder by hand and creates a brand-new project
        # with the SAME name at the SAME path!
        orig_rmtree(repo_path)
        _init_repo_with_commit(repo_path, filename="precious_new.txt", content="brand new\n")
        self.h.cstore.add_project("recreated", str(repo_path), None, "local", fleet_owned=True)

        # Calling retry on the stale cockpit error MUST NOT delete the new folder!
        retried = self.h.client.dismiss_project_deletion(del_id, cockpit_key, action="retry")
        self.assertEqual(
            retried["deletion"]["machines"][cockpit_key]["detail"],
            "kept folder in use by current project: recreated",
        )
        self.assertTrue((repo_path / "precious_new.txt").exists())
        self.assertEqual(
            (repo_path / "precious_new.txt").read_text(encoding="utf-8"),
            "brand new\n",
        )

    def test_list_tasks_failure_refuses_delete_and_mid_delete_lease_defers_rmtree(self):
        repo_path = self.h.projects_root / "guardproj"
        head_sha = _init_repo_with_commit(repo_path)
        self.h.cstore.add_project(
            "guardproj", str(repo_path), "https://github.com/test/guardproj", "remote",
            fleet_owned=True,
        )
        self.h.qstore.register_project("guardproj", "https://github.com/test/guardproj")
        self.h.register_runner_heartbeat(self.h.local_host, online=True)
        tid = self.h.qstore.submit("guardproj", head_sha, "work", "README.md", "true")

        # 1. If list_tasks raises during delete, refuse 502 (fail closed!).
        orig_list_tasks = self.h.qactions.list_tasks
        self.h.qactions.list_tasks = lambda: (_ for _ in ()).throw(
            cockpit_server.QueueUnreachable("tasks down")
        )
        try:
            with self.assertRaises(fleet_cockpit_client.CockpitError) as ctx:
                self.h.client.delete_project("guardproj", "guardproj")
            self.assertEqual(ctx.exception.status, 502)
            self.assertTrue(repo_path.exists())
        finally:
            self.h.qactions.list_tasks = orig_list_tasks

        # 2. If the local runner leases a task BETWEEN the plan and the tombstone,
        #    the post-tombstone re-check catches it, keeps the folder, and records
        #    a retryable <local>-cockpit error!
        orig_q_delete = self.h.qactions.delete_project
        leased = {}

        def _delete_with_mid_race(*a, **kw):
            leased["lease"] = self.h.qstore.lease_work(
                self.h.local_host, ["vibe"], projects={"guardproj": ["work"]},
            )
            return orig_q_delete(*a, **kw)

        self.h.qactions.delete_project = _delete_with_mid_race
        try:
            result = self.h.client.delete_project("guardproj", "guardproj")
        finally:
            self.h.qactions.delete_project = orig_q_delete
        self.assertTrue(repo_path.exists(), "folder must be kept while mid-race local lease is active")
        del_id = result["deletion"]["id"]
        cockpit_key = self.h.local_host + "-cockpit"
        self.assertEqual(result["deletion"]["machines"][cockpit_key]["status"], "error")
        # Retrying while still busy refuses 409; after attempt completes, retry deletes it!
        with self.assertRaises(fleet_cockpit_client.CockpitError) as ctx_busy:
            self.h.client.dismiss_project_deletion(del_id, cockpit_key, action="retry")
        self.assertEqual(ctx_busy.exception.status, 409)
        self.h.qstore.complete_work(leased["lease"]["attempt_id"], self.h.local_host, exit_code=1, patch=b"")
        retried = self.h.client.dismiss_project_deletion(del_id, cockpit_key, action="retry")
        self.assertEqual(retried["deletion"]["machines"][cockpit_key]["status"], "done")
        self.assertFalse(repo_path.exists())

    def test_runner_worktree_rmtree_error_acks_error_then_retries_to_done(self):
        self.h.register_runner_heartbeat("node-a", online=True)
        r, rhome, cdir = self.h.make_runner("node-a")
        clone_dir = cdir / "flakywt"
        _init_repo_with_commit(clone_dir)
        r._auto_projects["flakywt"] = {
            "path": str(clone_dir), "url": "https://github.com/test/flakywt", "roles": ["work"],
        }
        r._save_auto_projects()
        r.projects = dict(r._auto_projects)
        r._remember_project_paths(r.projects)

        wt = rhome / "work" / "att_flaky1"
        wt.mkdir(parents=True)
        (wt / ".git").write_text("gitdir: %s/.git/worktrees/att_flaky1\n" % os.path.realpath(clone_dir))
        att = rhome / "attempts" / "att_flaky1"
        att.mkdir(parents=True)
        (att / "meta.json").write_text(json.dumps({"project": "flakywt"}))

        del_doc = self.h.qstore.delete_project("flakywt", repo_names=["flakywt"], machines=["node-a"])
        # Make worktree rmtree fail ONCE
        orig_rmtree = runner_mod.shutil.rmtree
        calls = {"n": 0}

        def _fail_once(path, *a, **kw):
            if os.path.realpath(str(path)) == os.path.realpath(str(wt)) and calls["n"] == 0:
                calls["n"] += 1
                raise OSError("temporary busy")
            return orig_rmtree(path, *a, **kw)

        runner_mod.shutil.rmtree = _fail_once
        try:
            r.sync_projects()
        finally:
            runner_mod.shutil.rmtree = orig_rmtree

        # First sync must ACK error and preserve attempt meta.json + known path for retry!
        entry1 = self.h.qstore.get_project_deletion(del_doc["id"])
        self.assertEqual(entry1["machines"]["node-a"]["status"], "error")
        self.assertTrue(wt.exists())
        self.assertTrue(att.exists())

        # Second sync retries automatically, removes worktree & attempt dir, and ACKs done!
        r._last_sync = None
        r.sync_projects()
        entry2 = self.h.qstore.get_project_deletion(del_doc["id"])
        self.assertEqual(entry2["machines"]["node-a"]["status"], "done")
        self.assertFalse(wt.exists())
        self.assertFalse(att.exists())

    def test_runner_clone_rmtree_error_survives_reload_and_retries(self):
        self.h.register_runner_heartbeat("node-a", online=True)
        r, _rh, cdir = self.h.make_runner(
            "node-a", projects_path=self.h.runner_projects_file,
        )
        clone = cdir / "flaky"
        _init_repo_with_commit(clone)
        r._auto_projects["flaky"] = {
            "path": str(clone), "url": "https://github.com/test/flaky",
            "roles": ["work"],
        }
        r._save_auto_projects()
        r.projects = dict(r._auto_projects)
        doc = self.h.qstore.delete_project("flaky", machines=["node-a"])

        orig = runner_mod.shutil.rmtree

        def fail_clone(path, *a, **kw):
            if os.path.realpath(str(path)) == os.path.realpath(str(clone)):
                raise OSError("busy")
            return orig(path, *a, **kw)

        runner_mod.shutil.rmtree = fail_clone
        try:
            r._sync_project_deletions()
        finally:
            runner_mod.shutil.rmtree = orig

        r.reload_projects()
        self.assertNotIn("flaky", r.projects)
        r._sync_project_deletions()
        self.assertFalse(clone.exists())
        state = self.h.qstore.get_project_deletion(doc["id"])["machines"]["node-a"]
        self.assertEqual(state["status"], "done")

    def test_stashes_and_detached_head_and_check_errors_reported(self):
        bare_remote = _init_bare_remote(self.h.tmp / "github_remote" / "stashed.git")
        repo_path = self.h.projects_root / "stashed"
        _init_repo_with_commit(repo_path)
        _git(repo_path, "remote", "add", "origin", bare_remote)
        _git(repo_path, "push", "-u", "origin", "main")
        (repo_path / "README.md").write_text("stashed edit\n", encoding="utf-8")
        _git(repo_path, "stash", "push", "-m", "wip stash")
        _git(repo_path, "checkout", "--detach", "HEAD")
        (repo_path / "det.txt").write_text("detached\n", encoding="utf-8")
        _git(repo_path, "add", "det.txt")
        _git(repo_path, "commit", "-m", "detached unpushed commit")

        self.h.cstore.add_project(
            "stashed", str(repo_path), "https://github.com/test/stashed", "remote",
            fleet_owned=True,
        )
        orig_list_tasks = self.h.qactions.list_tasks
        self.h.qactions.list_tasks = lambda: (_ for _ in ()).throw(
            cockpit_server.QueueUnreachable("queue down")
        )
        try:
            preview = self.h.client.preview_delete_project("stashed")
        finally:
            self.h.qactions.list_tasks = orig_list_tasks
        self.assertEqual(preview["warnings"]["unpushed_commits"][0]["count"], 1)
        self.assertEqual(preview["warnings"]["stashes"][0]["count"], 1)
        self.assertTrue(any("queue tasks" in e for e in preview["warnings"]["check_errors"]))

    def test_list_runners_failure_refuses_and_non_fatal_ai_settings_failure_completes(self):
        repo_path = self.h.projects_root / "resilient"
        _init_repo_with_commit(repo_path)
        self.h.cstore.add_project(
            "resilient", str(repo_path), "https://github.com/test/resilient", "remote",
            fleet_owned=True,
        )
        # A settings save naming vibe needs an online runner that advertises
        # vibe, and it must be registered before the runner list is broken.
        self.h.register_runner_heartbeat(
            "node-a", online=True, providers=["vibe"], roles=["work", "review"])
        self.h.state.update_ai_settings({
            "scope": "project",
            "project": "resilient",
            "roles": {"worker": {"provider": "vibe", "model": "deepseek-v4-1-flash-1017", "effort": "high"}},
        })
        orig_list_runners = self.h.qactions.list_runners
        self.h.qactions.list_runners = lambda: (_ for _ in ()).throw(
            cockpit_server.QueueUnreachable("runner list down")
        )
        try:
            with self.assertRaises(fleet_cockpit_client.CockpitError) as ctx:
                self.h.client.delete_project("resilient", "resilient")
            self.assertEqual(ctx.exception.status, 502)
            self.assertTrue(repo_path.exists())
        finally:
            self.h.qactions.list_runners = orig_list_runners

        # Broken save_ai_settings must not abort deletion halfway!
        orig_save = self.h.state.save_ai_settings
        self.h.state.save_ai_settings = lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk hiccup"))
        try:
            result = self.h.client.delete_project("resilient", "resilient")
        finally:
            self.h.state.save_ai_settings = orig_save
        self.assertTrue(result["deleted"])
        self.assertFalse(repo_path.exists())
        self.assertNotIn("resilient", [p["name"] for p in self.h.cstore.list_projects()])

    def test_atomic_list_projects_for_runner_never_reclones_tombstoned_project(self):
        self.h.register_runner_heartbeat("node-a", online=True)
        r, _rh, cdir = self.h.make_runner("node-a")
        cloned = []
        r.clone_fn = lambda url, tmpdir: cloned.append(url)
        # Simulate a stale/racing response carrying BOTH project and deletion
        r.get = lambda path: (200, {
            "projects": [{"name": "raceproj", "url": "https://github.com/test/raceproj"}],
            "deletions": [{"id": "del_race", "project": "raceproj", "repo_names": ["raceproj"]}],
        })
        r.post = lambda path, body: (200, {"ok": True})
        r._sync_projects_once()
        self.assertEqual(cloned, [], "tombstoned project must never be cloned even if listed")


@unittest.skipIf(fleet_tui is None, "textual/rich not installed")
class TestDeleteProjectTui(unittest.TestCase):
    def test_tui_preview_confirm_by_name_and_pending_offline_indicator(self):
        class FakeQueueClient:
            def __init__(self):
                self.projects = [
                    {"name": "agent-orchestrator", "url": "https://github.com/t/ao"},
                    {"name": "throwaway", "url": "https://github.com/t/throwaway"},
                ]

            def status(self):
                return []

            def list_runners(self):
                return [
                    {"runner": "node-a", "online": True, "projects": ["throwaway"]},
                    {"runner": "node-c", "online": False, "projects": ["throwaway"]},
                ]

            def list_projects(self):
                return list(self.projects)

        class FakeCockpitClient:
            def __init__(self, qclient):
                self.qclient = qclient
                self.deleted_calls = []
                self.deletions = []
                self.fail_preview = False

            def list_projects(self):
                return list(self.qclient.projects)

            def boss_auto_status(self):
                return None

            def project_deletions(self):
                return list(self.deletions)

            def preview_delete_project(self, name):
                if self.fail_preview:
                    raise fleet_cockpit_client.CockpitError(502, "preview timeout")
                return {
                    "project": name,
                    "local_machine": "node-a",
                    "will_delete": {
                        "folders": [{"name": name, "path": "/fleet/" + name}],
                        "queue_entries": [name],
                        "conversations": 2,
                        "conversation_titles": ["chat 1", "chat 2"],
                        "settings": True,
                    },
                    "will_keep": {"folders": [], "github": "never touched"},
                    "warnings": {
                        "unpushed_commits": [{"repo": name, "count": 1, "commits": ["abc1234 wip"], "no_remote": False}],
                        "unsaved_changes": [{"repo": name, "count": 1, "files": [" M foo.py"]}],
                        "stashes": [],
                        "running_tasks": [{"id": "t_1", "name": "throwaway: build", "status": "running"}],
                        "queued_tasks": [],
                        "active_chats": [],
                        "check_errors": [],
                        "uninspected_machines": ["node-c"],
                    },
                    "machines": [
                        {"machine": "node-a", "online": True, "status": "online"},
                        {"machine": "node-c", "online": False, "status": "offline"},
                    ],
                }

            def delete_project(self, name, confirm):
                self.deleted_calls.append((name, confirm))
                self.qclient.projects = [p for p in self.qclient.projects if p["name"] != name]
                deletion = {
                    "id": "del_abc123",
                    "project": name,
                    "repo_names": [name],
                    "created": time.time(),
                    "machines": {
                        "node-a": {"status": "done", "updated": time.time(), "detail": "removed clone"},
                        "node-c": {"status": "pending", "updated": time.time(), "detail": ""},
                    },
                }
                self.deletions = [deletion]
                return {
                    "deleted": True,
                    "project": name,
                    "deletion": deletion,
                    "removed_folders": ["/fleet/" + name],
                    "kept_folders": [],
                    "deleted_conversations": ["c1", "c2"],
                    "removed_settings": True,
                    "errors": [],
                }

            def dismiss_project_deletion(self, deletion_id, machine, action="dismiss"):
                for d in self.deletions:
                    if d["id"] == deletion_id:
                        d["machines"][machine] = {"status": "done", "updated": time.time(), "detail": "dismissed"}
                        return {"deletion": d}
                return {"deletion": {}}

        async def _run():
            qclient = FakeQueueClient()
            cclient = FakeCockpitClient(qclient)
            with tempfile.TemporaryDirectory() as cache_dir:
                app = fleet_tui.FleetTuiApp(
                    qclient, cockpit_client=cclient, cache_dir=cache_dir, refresh=60.0,
                )
                async with app.run_test(size=(110, 34)) as pilot:
                    await pilot.pause(0.2)
                    # Refuses agent-orchestrator
                    await app.set_project("agent-orchestrator")
                    app.action_delete_project()
                    await pilot.pause(0.1)
                    self.assertNotIsInstance(app.screen, fleet_tui.DeleteProjectScreen)

                    # Preview failure keeps delete disabled and refuses confirmation!
                    cclient.fail_preview = True
                    await app.set_project("throwaway")
                    app.action_delete_project()
                    await pilot.pause(0.2)
                    self.assertIsInstance(app.screen, fleet_tui.DeleteProjectScreen)
                    inp_fail = app.screen.query_one("#delete-confirm")
                    self.assertTrue(inp_fail.disabled)
                    await app.screen.on_input_submitted(
                        type("E", (), {"input": inp_fail, "value": "throwaway"})()
                    )
                    self.assertEqual(cclient.deleted_calls, [])
                    app.screen.action_back()
                    await pilot.pause(0.1)

                    # Now succeed preview load
                    cclient.fail_preview = False
                    app.action_delete_project()
                    await pilot.pause(0.2)
                    self.assertIsInstance(app.screen, fleet_tui.DeleteProjectScreen)
                    body_text = str(app.screen.query_one("#delete-body").render())
                    self.assertIn("unpushed commits", body_text)
                    self.assertIn("unsaved changes", body_text)
                    self.assertIn("running tasks", body_text)
                    self.assertIn("node-c: offline", body_text)

                    # Wrong name is rejected without calling server
                    inp = app.screen.query_one("#delete-confirm")
                    self.assertFalse(inp.disabled)
                    inp.value = "wrong"
                    await app.screen.on_input_submitted(
                        type("E", (), {"input": inp, "value": "wrong"})()
                    )
                    await pilot.pause(0.1)
                    self.assertEqual(cclient.deleted_calls, [])

                    # Exact name deletes and displays per-machine status
                    inp.value = "throwaway"
                    await app.screen.on_input_submitted(
                        type("E", (), {"input": inp, "value": "throwaway"})()
                    )
                    await pilot.pause(0.3)
                    self.assertEqual(cclient.deleted_calls, [("throwaway", "throwaway")])
                    done_text = str(app.screen.query_one("#delete-body").render())
                    self.assertIn("[done]", done_text)
                    self.assertIn("node-a", done_text)
                    self.assertIn("[pending]", done_text)
                    self.assertIn("node-c", done_text)

                    # Close back to main screen: summary shows pending offline delete!
                    app.screen.action_back()
                    await pilot.pause(0.2)
                    self.assertIn("pending delete: throwaway (node-c)", app._summary_text())

                    # Pressing D on "all" opens pending deletions view & dismissing clears it
                    app.action_delete_project()
                    await pilot.pause(0.1)
                    self.assertIsInstance(app.screen, fleet_tui.DeleteProjectScreen)
                    pending_text = str(app.screen.query_one("#delete-body").render())
                    self.assertIn("node-c", pending_text)
                    dis_inp = app.screen.query_one("#delete-dismiss")
                    await app.screen.on_input_submitted(
                        type("E", (), {"input": dis_inp, "value": "node-c"})()
                    )
                    await pilot.pause(0.2)
                    cleared_text = str(app.screen.query_one("#delete-body").render())
                    self.assertIn("No pending project deletions", cleared_text)

        asyncio.run(_run())


class TestDeletedProjectSidebarAndRestartPersistence(unittest.TestCase):
    """Regression tests for deleted projects disappearing from the sidebar,
    staying gone across runner & TUI restarts, and reappearing if recreated."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.h = _Harness(self._tmp.name)

    def tearDown(self):
        self.h.close()
        self._tmp.cleanup()

    def test_extract_projects_hides_deleted_from_old_tasks_and_runners_and_shows_when_recreated(self):
        import fleet_tui_model as model

        del_ts = 1_700_000_500.0
        tasks = [
            {"id": "t1", "project": "myprod", "status": "cancelled", "created": del_ts - 100.0,
             "attempts": [{"kind": "worker", "started": del_ts - 10.0, "ended": del_ts + 5.0}]},
            {"id": "t2", "project": "fleet-src", "status": "cancelled", "created": del_ts - 50.0},
            {"id": "t3", "project": "sandbox", "status": "applied", "created": del_ts - 20.0},
        ]
        runners = [
            {"runner": "oracle-main", "projects": {"myprod": ["work"], "fleet-src": ["work"], "sandbox": ["work"]}},
        ]
        registered = [{"name": "sandbox", "url": None}]
        deletions = [
            {"id": "del_1", "project": "myprod", "repo_names": ["myprod"], "created": del_ts},
            {"id": "del_2", "project": "fleet-src", "repo_names": ["fleet-src"], "created": del_ts},
        ]

        names = model.extract_projects(tasks, runners, registered, deletions=deletions)
        self.assertEqual(names, ["all", "sandbox"])

        # Recreating a project with the same name brings it right back.
        recreated = [{"name": "sandbox", "url": None}, {"name": "myprod", "url": None, "created": del_ts + 10.0}]
        names_recreated = model.extract_projects(tasks, runners, recreated, deletions=deletions)
        self.assertEqual(names_recreated, ["all", "myprod", "sandbox"])

    def test_remote_runner_removes_manual_projects_entry_and_stays_gone_after_restart(self):
        # Create a non-runner-cloned folder listed in node-a's static projects.json
        # (just like fleet-src on oracle-main / vivobook).
        manual_repo = self.h.tmp / "user-fleet-src"
        _init_repo_with_commit(manual_repo)
        self.h.cstore.add_project(
            "fleet-src", str(manual_repo), None, "local", fleet_owned=False,
        )
        node_a_pfile = self.h.tmp / "node-a-projects.json"
        node_a_pfile.write_text(json.dumps({
            "projects": [
                {"name": "fleet-src", "path": str(manual_repo)},
                {"name": "agent-orchestrator", "path": str(self.h.tmp / "ao")},
            ]
        }), encoding="utf-8")
        self.h.register_runner_heartbeat("node-a", online=True)

        r_a, rhome_a, cdir_a = self.h.make_runner("node-a", projects_path=node_a_pfile)
        r_a.reload_projects()
        self.assertIn("fleet-src", r_a.projects)

        # Delete via cockpit
        res = self.h.client.delete_project("fleet-src", "fleet-src")
        self.assertTrue(res["deleted"])

        # Online runner processes deletion: keeps non-runner-cloned folder on disk,
        # removes fleet-src from its own projects.json, and stops advertising it.
        r_a.sync_projects()
        self.assertTrue(manual_repo.exists(), "non-runner-cloned folder must stay untouched")
        self.assertNotIn("fleet-src", r_a.projects)
        doc = json.loads(node_a_pfile.read_text(encoding="utf-8"))
        self.assertEqual([p["name"] for p in doc["projects"]], ["agent-orchestrator"])

        # Simulate runner restart (brand-new Runner instance, empty in-memory state)
        r_a_restarted = _make_runner_instance(
            rhome_a, cdir_a, self.h.queue_url, self.h.runner_tokens["node-a"],
            projects=runner_mod._load_projects(node_a_pfile),
            projects_path=node_a_pfile,
        )
        r_a_restarted.reload_projects()
        r_a_restarted.sync_projects()
        self.assertNotIn("fleet-src", r_a_restarted.projects)

        # Recreating a project with the same name later works normally!
        self.h.now += 100.0
        recreated_repo = self.h.tmp / "recreated-fleet-src"
        _init_repo_with_commit(recreated_repo)
        doc["projects"].append({"name": "fleet-src", "path": str(recreated_repo)})
        node_a_pfile.write_text(json.dumps(doc), encoding="utf-8")
        r_a_restarted.reload_projects()
        r_a_restarted.sync_projects()
        self.assertIn("fleet-src", r_a_restarted.projects)

    def test_already_acked_deletion_prunes_stale_manual_projects_on_restart_without_deleting_files(self):
        # Simulate pre-upgrade state: deletion was already ACK'd as done,
        # yet node-b's projects.json still has the old entry from before deletion.
        old_repo = self.h.tmp / "pre-upgrade-fleet-src"
        _init_repo_with_commit(old_repo)
        node_b_pfile = self.h.tmp / "node-b-projects.json"
        node_b_pfile.write_text(json.dumps({
            "projects": [{"name": "fleet-src", "path": str(old_repo)}]
        }), encoding="utf-8")
        # Set projects.json mtime strictly before deletion timestamp
        old_mtime = self.h.now - 300.0
        os.utime(node_b_pfile, (old_mtime, old_mtime))

        self.h.register_runner_heartbeat("node-b", online=True)
        deletion = self.h.qstore.delete_project(
            "fleet-src", repo_names=["fleet-src"], machines=["node-b"],
        )
        self.h.qstore.ack_project_deletion(deletion["id"], "node-b", status="done", detail="kept")

        # Runner restarts onto new code with no deleted_projects.json yet
        r_b, rhome_b, cdir_b = self.h.make_runner("node-b", projects_path=node_b_pfile)
        r_b.reload_projects()
        self.assertIn("fleet-src", r_b.projects)
        r_b.sync_projects()

        # Entry is pruned from projects.json, folder is untouched on disk,
        # and runner does not advertise fleet-src.
        self.assertTrue(old_repo.exists())
        self.assertNotIn("fleet-src", r_b.projects)
        doc = json.loads(node_b_pfile.read_text(encoding="utf-8"))
        self.assertEqual(doc["projects"], [])

        # Recreating a local project with the same name later is NEVER pruned!
        self.h.now += 50.0
        doc["projects"].append({"name": "fleet-src", "path": str(old_repo)})
        node_b_pfile.write_text(json.dumps(doc), encoding="utf-8")
        new_mtime = self.h.now
        os.utime(node_b_pfile, (new_mtime, new_mtime))
        r_b2 = _make_runner_instance(
            rhome_b, cdir_b, self.h.queue_url, self.h.runner_tokens["node-b"],
            projects=runner_mod._load_projects(node_b_pfile),
            projects_path=node_b_pfile,
        )
        r_b2.reload_projects()
        r_b2.sync_projects()
        self.assertIn("fleet-src", r_b2.projects)

    def test_readonly_projects_file_persists_hidden_state_across_restart(self):
        ro_repo = self.h.tmp / "ro-proj"
        _init_repo_with_commit(ro_repo)
        ro_dir = self.h.tmp / "ro-dir"
        ro_dir.mkdir()
        ro_pfile = ro_dir / "projects.json"
        ro_pfile.write_text(json.dumps({
            "projects": [{"name": "ro-proj", "path": str(ro_repo)}]
        }), encoding="utf-8")
        self.h.cstore.add_project("ro-proj", str(ro_repo), None, "local", fleet_owned=False)
        self.h.register_runner_heartbeat("node-c", online=True)

        r_c, rhome_c, cdir_c = self.h.make_runner("node-c", projects_path=ro_pfile)
        r_c.reload_projects()
        self.assertIn("ro-proj", r_c.projects)

        # Make directory read-only so atomic temp file replacement fails
        os.chmod(ro_dir, 0o555)
        try:
            self.h.client.delete_project("ro-proj", "ro-proj")
            r_c.sync_projects()
            self.assertNotIn("ro-proj", r_c.projects)

            # Restarted runner still hides ro-proj via persisted deleted_projects.json!
            r_c2 = _make_runner_instance(
                rhome_c, cdir_c, self.h.queue_url, self.h.runner_tokens["node-c"],
                projects=runner_mod._load_projects(ro_pfile),
                projects_path=ro_pfile,
            )
            r_c2.reload_projects()
            self.assertNotIn("ro-proj", r_c2.projects)
        finally:
            os.chmod(ro_dir, 0o755)

    def test_queue_lease_strips_pending_deleted_projects_from_runner(self):
        self.h.qstore.register_project("gone", "https://github.com/test/gone")
        self.h.qstore.delete_project("gone", repo_names=["gone"], machines=["node-a"])
        # Runner polls lease before processing deletion -> queue strips "gone"
        self.h.qstore.lease_work(
            "node-a", ["vibe"],
            projects={"gone": ["work", "review"], "sandbox": ["work", "review"]},
        )
        runners = {r["runner"]: r for r in self.h.qstore.list_runners()}
        self.assertNotIn("gone", runners["node-a"]["projects"])
        self.assertIn("sandbox", runners["node-a"]["projects"])

    @unittest.skipIf(fleet_tui is None, "textual / fleet_tui not available")
    def test_tui_sidebar_hides_deleted_project_with_old_tasks_persists_across_restart_and_reappears_on_recreate(self):
        import fleet_tui_cache

        del_ts = 1_700_000_500.0

        class FakeQueueClient:
            def __init__(self):
                self.tasks = [
                    {"id": "t-old-myprod", "project": "myprod", "status": "cancelled",
                     "created": del_ts - 100.0, "attempts": []},
                    {"id": "t-old-fsrc", "project": "fleet-src", "status": "cancelled",
                     "created": del_ts - 100.0, "attempts": []},
                    {"id": "t-live", "project": "sandbox", "status": "applied",
                     "created": del_ts - 50.0, "attempts": []},
                ]
                self.runners = [
                    {"runner": "worker1", "online": True, "paused": False,
                     "providers": ["vibe"], "health": {"ok": True},
                     "projects": {"sandbox": ["work", "review"], "fleet-src": ["work", "review"]}},
                ]
                self.projects = [{"name": "sandbox", "url": None}]
                self.deletions = [
                    {"id": "del_m", "project": "myprod", "repo_names": ["myprod"],
                     "created": del_ts, "machines": {"worker1": {"status": "done", "detail": ""}}},
                    {"id": "del_f", "project": "fleet-src", "repo_names": ["fleet-src"],
                     "created": del_ts, "machines": {"worker1": {"status": "done", "detail": ""}}},
                ]

            def status(self):
                return list(self.tasks)

            def list_runners(self):
                return list(self.runners)

            def list_projects(self):
                return list(self.projects)

            def list_project_deletions(self):
                return list(self.deletions)

        class FakeCockpitClient:
            def __init__(self, qclient):
                self.qclient = qclient

            def list_projects(self):
                return list(self.qclient.projects)

            def project_deletions(self):
                return list(self.qclient.deletions)

            def boss_auto_status(self):
                return None

        async def _run():
            qclient = FakeQueueClient()
            cclient = FakeCockpitClient(qclient)
            with tempfile.TemporaryDirectory() as cache_dir:
                # 1. Start TUI with cockpit: myprod & fleet-src must NOT appear in sidebar
                app = fleet_tui.FleetTuiApp(
                    qclient, cockpit_client=cclient, cache_dir=cache_dir, refresh=60.0,
                )
                async with app.run_test(size=(110, 34)) as pilot:
                    await pilot.pause(0.25)
                    self.assertEqual(app._sidebar_names, ["all", "sandbox"])

                # Snapshot cache persisted deletions so restart never flashes deleted names
                snap = fleet_tui_cache.load_snapshot(cache_dir)
                self.assertIsNotNone(snap)
                self.assertEqual(len(snap.get("deletions") or []), 2)

                # 2. Restart TUI (even without cockpit -> falls back to queue client deletions!)
                app2 = fleet_tui.FleetTuiApp(
                    qclient, cockpit_client=None, cache_dir=cache_dir, refresh=60.0,
                )
                async with app2.run_test(size=(110, 34)) as pilot:
                    await pilot.pause(0.25)
                    self.assertEqual(app2._sidebar_names, ["all", "sandbox"])

                # 3. Recreate "myprod" -> immediately shows up normally in sidebar!
                qclient.projects.append({"name": "myprod", "url": None, "created": del_ts + 50.0})
                app3 = fleet_tui.FleetTuiApp(
                    qclient, cockpit_client=cclient, cache_dir=cache_dir, refresh=60.0,
                )
                async with app3.run_test(size=(110, 34)) as pilot:
                    await pilot.pause(0.25)
                    self.assertEqual(app3._sidebar_names, ["all", "myprod", "sandbox"])

        asyncio.run(_run())

    def test_two_already_acked_deletions_both_pruned_from_same_projects_file(self):
        # Blocker 1 regression: pruning the first deletion must NOT update mtime
        # and cause the second stale deletion in the same file to be skipped.
        repo_a = self.h.tmp / "stale-myprod"
        repo_b = self.h.tmp / "stale-fleet-src"
        repo_keep = self.h.tmp / "keep-ao"
        _init_repo_with_commit(repo_a)
        _init_repo_with_commit(repo_b)
        _init_repo_with_commit(repo_keep)
        pfile = self.h.tmp / "two-stale-projects.json"
        pfile.write_text(json.dumps({
            "projects": [
                {"name": "myprod", "path": str(repo_a)},
                {"name": "fleet-src", "path": str(repo_b)},
                {"name": "agent-orchestrator", "path": str(repo_keep)},
            ]
        }), encoding="utf-8")
        old_mtime = self.h.now - 300.0
        os.utime(pfile, (old_mtime, old_mtime))

        self.h.register_runner_heartbeat("node-a", online=True)
        d1 = self.h.qstore.delete_project("myprod", repo_names=["myprod"], machines=["node-a"])
        self.h.qstore.ack_project_deletion(d1["id"], "node-a", status="done", detail="done")
        self.h.now += 10.0
        d2 = self.h.qstore.delete_project("fleet-src", repo_names=["fleet-src"], machines=["node-a"])
        self.h.qstore.ack_project_deletion(d2["id"], "node-a", status="done", detail="done")

        r_a, _rh, _cd = self.h.make_runner("node-a", projects_path=pfile)
        r_a.reload_projects()
        r_a.sync_projects()
        self.assertNotIn("myprod", r_a.projects)
        self.assertNotIn("fleet-src", r_a.projects)
        self.assertIn("agent-orchestrator", r_a.projects)
        self.assertTrue(repo_a.exists() and repo_b.exists())
        doc = json.loads(pfile.read_text(encoding="utf-8"))
        self.assertEqual([p["name"] for p in doc["projects"]], ["agent-orchestrator"])

    def test_runner_without_allowed_remotes_prunes_acked_deletions_on_lease(self):
        # Blocker 2 regression: runner with allowed_remotes=None still prunes
        # already-ACK'd deletions without auto-cloning, and retries if queue fails.
        repo_f = self.h.tmp / "no-remotes-fleet-src"
        _init_repo_with_commit(repo_f)
        pfile = self.h.tmp / "no-remotes-projects.json"
        pfile.write_text(json.dumps({
            "projects": [{"name": "fleet-src", "path": str(repo_f)}]
        }), encoding="utf-8")
        old_mtime = self.h.now - 300.0
        os.utime(pfile, (old_mtime, old_mtime))

        self.h.register_runner_heartbeat("node-b", online=True)
        d1 = self.h.qstore.delete_project("fleet-src", repo_names=["fleet-src"], machines=["node-b"])
        self.h.qstore.ack_project_deletion(d1["id"], "node-b", status="done", detail="kept")

        r_b = _make_runner_instance(
            self.h.tmp / "rhome-no-remotes", self.h.tmp / "cdir-no-remotes",
            self.h.queue_url, self.h.runner_tokens["node-b"],
            projects=runner_mod._load_projects(pfile),
            projects_path=pfile,
            allowed_remotes=None,
        )
        r_b.lease()
        self.assertIsNotNone(r_b._last_deletions_sync)
        self.assertNotIn("fleet-src", r_b.projects)
        self.assertTrue(repo_f.exists())
        doc = json.loads(pfile.read_text(encoding="utf-8"))
        self.assertEqual(doc["projects"], [])

    def test_project_recreated_only_on_remote_runner_projects_json_shows_in_sidebar(self):
        # Blocker 3 regression: runner drops deleted project, then later
        # advertises a newly recreated entry -> projects_since > deletion.created
        # -> extract_projects shows it in the sidebar!
        import fleet_tui_model as model

        self.h.qstore.lease_work("node-a", ["vibe"], projects={"remproj": ["work"], "sandbox": ["work"]})
        self.h.now += 10.0
        del_doc = self.h.qstore.delete_project("remproj", repo_names=["remproj"], machines=["node-a"])
        self.h.qstore.ack_project_deletion(del_doc["id"], "node-a", status="done", detail="done")

        # While still deleted, extract_projects hides it
        runners_after_del = self.h.qstore.list_runners()
        self.assertEqual(
            model.extract_projects([], runners_after_del, [], deletions=[del_doc]),
            ["all", "sandbox"],
        )

        # Later recreated on remote runner only -> runner starts advertising again
        self.h.now += 50.0
        self.h.qstore.lease_work("node-a", ["vibe"], projects={"remproj": ["work"], "sandbox": ["work"]})
        runners_recreated = self.h.qstore.list_runners()
        self.assertEqual(
            model.extract_projects([], runners_recreated, [], deletions=[del_doc]),
            ["all", "remproj", "sandbox"],
        )

    def test_local_recreate_refused_while_deletion_pending_and_lost_ack_does_not_delete_recreated(self):
        # Blocker 4 regression:
        # (a) add_local_project refuses 409 while deletion is still pending
        # (b) lost ACK on an already-applied del_id re-ACKs without touching a recreated project
        self.h.register_runner_heartbeat("node-c", online=False)
        local_dir = self.h.projects_root / "locproj"
        _init_repo_with_commit(local_dir)
        self.h.cstore.add_project("locproj", str(local_dir), None, "local", fleet_owned=True)
        res = self.h.client.delete_project("locproj", "locproj")
        del_id = res["deletion"]["id"]

        # While node-c is still pending, recreating locproj locally must 409!
        with self.assertRaises(fleet_cockpit_client.CockpitError) as ctx:
            self.h.client.create_project("locproj", "")
        self.assertEqual(ctx.exception.status, 409)

        # Simulate runner applied del_id locally, saved applied_ids, but ACK was lost
        # and then project was recreated after dismiss -> re-receiving del_id only re-ACKs!
        r_c, _rh, _cd = self.h.make_runner("node-c", projects_path=self.h.runner_projects_file)
        r_c._applied_deletion_ids.add(del_id)
        new_repo = self.h.tmp / "recreated-locproj"
        _init_repo_with_commit(new_repo)
        cockpit_server.append_runner_project(str(self.h.runner_projects_file), "locproj", str(new_repo))
        r_c.reload_projects()
        self.assertIn("locproj", r_c.projects)
        r_c.sync_projects()
        # Re-ACK'd without deleting the recreated entry from projects.json!
        self.assertIn("locproj", r_c.projects)
        doc = json.loads(self.h.runner_projects_file.read_text(encoding="utf-8"))
        self.assertIn("locproj", [p["name"] for p in doc["projects"]])

    @unittest.skipIf(fleet_tui is None, "textual / fleet_tui not available")
    def test_tui_keeps_last_known_deletions_when_both_sources_fail(self):
        # Blocker 5 regression: transient failure on deletion fetch must NEVER
        # wipe last known deletions and resurrect deleted projects in the sidebar.
        del_ts = 1_700_000_500.0

        class FlakyQueueClient:
            def __init__(self):
                self.fail_deletions = False

            def status(self):
                return [
                    {"id": "t-old", "project": "myprod", "status": "cancelled",
                     "created": del_ts - 50.0, "attempts": []},
                    {"id": "t-ok", "project": "sandbox", "status": "applied",
                     "created": del_ts - 10.0, "attempts": []},
                ]

            def list_runners(self):
                return []

            def list_projects(self):
                return [{"name": "sandbox", "url": None}]

            def list_project_deletions(self):
                if self.fail_deletions:
                    raise RuntimeError("transient 502")
                return [{"id": "del_m", "project": "myprod", "repo_names": ["myprod"], "created": del_ts}]

        async def _run():
            qclient = FlakyQueueClient()
            with tempfile.TemporaryDirectory() as cache_dir:
                app = fleet_tui.FleetTuiApp(
                    qclient, cockpit_client=None, cache_dir=cache_dir, refresh=60.0,
                )
                async with app.run_test(size=(110, 34)) as pilot:
                    await pilot.pause(0.25)
                    self.assertEqual(app._sidebar_names, ["all", "sandbox"])

                    # Now deletion endpoint fails -> myprod must STAY hidden!
                    qclient.fail_deletions = True
                    await app._rebuild()
                    await pilot.pause(0.25)
                    self.assertEqual(app._sidebar_names, ["all", "sandbox"])

        asyncio.run(_run())

    def test_dismissed_offline_machine_returning_never_readvertises_deleted_auto_clone(self):
        # Round 2 Blocker 1 regression:
        # 1. auto-cloned project on offline node-c; user deletes project and dismisses node-c.
        # 2. node-c later comes back online -> receives deleted_projects (not pending).
        # 3. node-c hides it without deleting folder, never advertises it even after restart!
        # 4. Re-registering the project later unhides it normally.
        self.h.register_runner_heartbeat("node-c", online=False)
        r_c, rhome_c, cdir_c = self.h.make_runner("node-c")
        clone_c = cdir_c / "dismissedproj"
        _init_repo_with_commit(clone_c)
        r_c._record_auto_project("dismissedproj", str(clone_c), "https://github.com/test/dismissedproj")
        self.h.qstore.register_project("dismissedproj", "https://github.com/test/dismissedproj")

        del_doc = self.h.qstore.delete_project(
            "dismissedproj", repo_names=["dismissedproj"], machines=["node-c"],
        )
        # Operator dismisses offline node-c
        self.h.qstore.ack_project_deletion(del_doc["id"], "node-c", status="done", detail="dismissed")

        # node-c comes back online and syncs
        r_c.sync_projects()
        self.assertTrue(clone_c.exists(), "dismissed prune must not delete folders")
        self.assertNotIn("dismissedproj", r_c.projects)

        # Restart node-c -> STILL hidden!
        r_c2 = _make_runner_instance(
            rhome_c, cdir_c, self.h.queue_url, self.h.runner_tokens["node-c"],
        )
        r_c2.reload_projects()
        r_c2.sync_projects()
        self.assertNotIn("dismissedproj", r_c2.projects)

        # Re-register dismissedproj later -> unhides normally!
        self.h.now += 50.0
        self.h.qstore.register_project("dismissedproj", "https://github.com/test/dismissedproj")
        r_c2._last_sync = None
        r_c2.sync_projects()
        self.assertIn("dismissedproj", r_c2.projects)

    @unittest.skipIf(fleet_tui is None, "textual / fleet_tui not available")
    def test_tui_startup_with_empty_cache_preserves_explicit_project_arg(self):
        # Round 2 Blocker 2 regression: fleet tui --project alpha with empty
        # cache must NOT reset active project to "all" before the first fetch.
        class SimpleQueueClient:
            def status(self):
                return []

            def list_runners(self):
                return []

            def list_projects(self):
                return [{"name": "alpha", "url": "https://github.com/test/alpha"}]

            def list_project_deletions(self):
                return []

        async def _run():
            with tempfile.TemporaryDirectory() as cache_dir:
                app = fleet_tui.FleetTuiApp(
                    SimpleQueueClient(), project="alpha", cache_dir=cache_dir, refresh=60.0,
                )
                async with app.run_test(size=(110, 34)) as pilot:
                    await pilot.pause(0.25)
                    self.assertEqual(app._active_project, "alpha")
                    self.assertEqual(app._sidebar_names, ["all", "alpha"])

        asyncio.run(_run())

    def test_runner_without_allowed_remotes_repeats_deletion_sync_after_sync_interval(self):
        # Runner with allowed_remotes=None must re-check completed deletions
        # once SYNC_INTERVAL elapses (not only once at startup).
        repo_f = self.h.tmp / "repeat-sync-proj"
        _init_repo_with_commit(repo_f)
        pfile = self.h.tmp / "repeat-sync-projects.json"
        pfile.write_text(json.dumps({
            "projects": [{"name": "repeatsync", "path": str(repo_f)}]
        }), encoding="utf-8")
        old_mtime = self.h.now - 300.0
        os.utime(pfile, (old_mtime, old_mtime))

        clock_now = [1000.0]
        r_b = _make_runner_instance(
            self.h.tmp / "rhome-repeat", self.h.tmp / "cdir-repeat",
            self.h.queue_url, self.h.runner_tokens["node-b"],
            projects=runner_mod._load_projects(pfile),
            projects_path=pfile,
            allowed_remotes=None,
        )
        r_b.clock = lambda: clock_now[0]

        # First lease syncs when no deletion exists yet
        r_b.lease()
        self.assertIn("repeatsync", r_b.projects)

        # Later a deletion is recorded & dismissed while runner stays up
        d1 = self.h.qstore.delete_project("repeatsync", repo_names=["repeatsync"], machines=["node-b"])
        self.h.qstore.ack_project_deletion(d1["id"], "node-b", status="done", detail="dismissed")

        # Advance runner clock past SYNC_INTERVAL and call lease() again -> pruned!
        clock_now[0] += runner_mod.SYNC_INTERVAL + 5.0
        r_b.lease()
        self.assertNotIn("repeatsync", r_b.projects)
        self.assertTrue(repo_f.exists())
        doc = json.loads(pfile.read_text(encoding="utf-8"))
        self.assertEqual(doc["projects"], [])

    def test_manual_recreation_not_hidden_by_old_auto_clone_record(self):
        # A dismissed runner still has an old auto-clone record, and the user
        # manually recreated the same name in projects.json AFTER the deletion.
        # Syncing must keep the newer manual entry visible (not hide it).
        self.h.register_runner_heartbeat("node-c", online=False)
        manual_repo = self.h.tmp / "manual-recreated"
        _init_repo_with_commit(manual_repo)
        pfile = self.h.tmp / "manual-and-auto-projects.json"
        pfile.write_text(json.dumps({"projects": []}), encoding="utf-8")

        r_c, _rh, cdir_c = self.h.make_runner("node-c", projects_path=pfile)
        old_clone = cdir_c / "reborn"
        _init_repo_with_commit(old_clone)
        r_c._record_auto_project("reborn", str(old_clone), "https://github.com/test/reborn")

        d1 = self.h.qstore.delete_project("reborn", repo_names=["reborn"], machines=["node-c"])
        self.h.qstore.ack_project_deletion(d1["id"], "node-c", status="done", detail="dismissed")

        # User manually adds the recreated repo to projects.json strictly AFTER deletion
        pfile.write_text(json.dumps({
            "projects": [{"name": "reborn", "path": str(manual_repo)}]
        }), encoding="utf-8")
        newer_mtime = self.h.now + 30.0
        os.utime(pfile, (newer_mtime, newer_mtime))
        r_c.reload_projects()
        r_c.sync_projects()
        self.assertIn("reborn", r_c.projects)
        self.assertEqual(r_c.projects["reborn"]["path"], str(manual_repo))

    def test_local_project_creation_offline_queue_succeeds_for_new_and_502_for_deleted(self):
        # Record a deletion for "wasdeleted", then simulate an unreachable queue:
        # creating a brand-new local project succeeds (no queue call needed),
        # while recreating "wasdeleted" fails closed with 502.
        local_dir = self.h.projects_root / "wasdeleted"
        _init_repo_with_commit(local_dir)
        self.h.cstore.add_project("wasdeleted", str(local_dir), None, "local", fleet_owned=True)
        self.h.register_runner_heartbeat("node-c", online=False)
        self.h.client.delete_project("wasdeleted", "wasdeleted")

        # Point cockpit's queue_actions at an unreachable queue
        orig_queue = self.h.state.queue_actions
        try:
            class _OfflineQueue:
                def project_deletions(self):
                    raise cockpit_server.QueueUnreachable("queue down")

            self.h.state.queue_actions = _OfflineQueue()
            # Brand-new project succeeds offline!
            created = self.h.client.create_project("brandnewlocal", "")
            self.assertEqual(created["name"], "brandnewlocal")
            # Recreating a deleted project fails closed with 502!
            with self.assertRaises(fleet_cockpit_client.CockpitError) as ctx:
                self.h.client.create_project("wasdeleted", "")
            self.assertEqual(ctx.exception.status, 502)
        finally:
            self.h.state.queue_actions = orig_queue

    def test_dismissed_auto_clone_reused_with_different_url_never_binds_old_clone(self):
        # Blocker 1 regression: if a dismissed offline runner still has an old
        # auto-clone for URL A, re-registering the same name with URL B must
        # NOT unhide and advertise the old clone.
        self.h.register_runner_heartbeat("node-c", online=False)
        r_c, rhome_c, cdir_c = self.h.make_runner("node-c")
        clone_c = cdir_c / "reusedurl"
        _init_repo_with_commit(clone_c)
        r_c._record_auto_project("reusedurl", str(clone_c), "https://github.com/test/old-repo")
        self.h.qstore.register_project("reusedurl", "https://github.com/test/old-repo")

        del_doc = self.h.qstore.delete_project(
            "reusedurl", repo_names=["reusedurl"], machines=["node-c"],
        )
        self.h.qstore.ack_project_deletion(del_doc["id"], "node-c", status="done", detail="dismissed")
        r_c.sync_projects()
        self.assertNotIn("reusedurl", r_c.projects)
        self.assertTrue(clone_c.exists())

        # Re-register the same project name with a DIFFERENT repository URL
        self.h.now += 50.0
        self.h.qstore.register_project("reusedurl", "https://github.com/test/different-repo")
        r_c._last_sync = None
        r_c.sync_projects()
        self.assertNotIn("reusedurl", r_c.projects)
        self.assertTrue(clone_c.exists(), "must never delete dismissed clone folder")

        # Also test WITHOUT an intermediate sync between deletion and re-registration:
        # offline node-b holds URL A, deleted & dismissed, then re-registered with
        # URL B before node-b ever returns -> sync hides the old clone & persists it!
        self.h.register_runner_heartbeat("node-b", online=False)
        r_b, rhome_b, cdir_b = self.h.make_runner("node-b")
        clone_b = cdir_b / "nointermed"
        _init_repo_with_commit(clone_b)
        r_b._record_auto_project("nointermed", str(clone_b), "https://github.com/test/url-a")
        self.h.qstore.register_project("nointermed", "https://github.com/test/url-a")
        d2 = self.h.qstore.delete_project(
            "nointermed", repo_names=["nointermed"], machines=["node-b"],
        )
        for mname in list((d2.get("machines") or {}).keys()):
            self.h.qstore.ack_project_deletion(d2["id"], mname, status="done", detail="dismissed")
        self.h.now += 50.0
        self.h.qstore.register_project("nointermed", "https://github.com/test/url-b")
        # node-b returns AFTER re-registration (no intermediate sync!)
        r_b.sync_projects()
        self.assertNotIn("nointermed", r_b.projects)
        self.assertTrue(clone_b.exists())
        # Restarted node-b still hides the mismatched old clone!
        r_b2 = _make_runner_instance(
            rhome_b, cdir_b, self.h.queue_url, self.h.runner_tokens["node-b"],
        )
        r_b2.reload_projects()
        r_b2.sync_projects()
        self.assertNotIn("nointermed", r_b2.projects)

    def test_preupgrade_same_path_local_recreation_kept_after_upgrade(self):
        # Blocker 2 regression: on old code, a project was deleted & ACK'd,
        # then recreated locally at the SAME path (so repo_paths.json has it
        # without a timestamp, no deleted_projects.json exists yet, and
        # projects.json mtime is newer than deletion.created). Upgrading must
        # NOT prune the validly recreated live local project!
        same_repo = self.h.tmp / "same-path-local"
        _init_repo_with_commit(same_repo)
        pfile = self.h.tmp / "preupgrade-recreated.json"
        pfile.write_text(json.dumps({
            "projects": [{"name": "localreborn", "path": str(same_repo)}]
        }), encoding="utf-8")
        d1 = self.h.qstore.delete_project(
            "localreborn", repo_names=["localreborn"], machines=["node-b"],
        )
        self.h.qstore.ack_project_deletion(d1["id"], "node-b", status="done", detail="done")
        # Recreated AFTER deletion -> projects.json mtime > del_created
        newer = self.h.now + 60.0
        os.utime(pfile, (newer, newer))
        rhome_b = self.h.tmp / "runner_preupgrade_reborn"
        cdir_b = rhome_b / "clones"
        rhome_b.mkdir(parents=True, exist_ok=True)
        cdir_b.mkdir(parents=True, exist_ok=True)
        # Pre-upgrade repo_paths.json already lists same_repo, no deleted_projects.json
        (rhome_b / "repo_paths.json").write_text(
            json.dumps({"localreborn": [str(same_repo)]}), encoding="utf-8"
        )
        r_b = _make_runner_instance(
            rhome_b, cdir_b, self.h.queue_url, self.h.runner_tokens["node-b"],
            projects=runner_mod._load_projects(pfile),
            projects_path=pfile,
        )
        r_b.reload_projects()
        r_b.sync_projects()
        self.assertIn("localreborn", r_b.projects)
        doc = json.loads(pfile.read_text(encoding="utf-8"))
        self.assertEqual([p["name"] for p in doc["projects"]], ["localreborn"])

    def test_unrelated_projects_json_edit_does_not_resurrect_hidden_or_stale_project(self):
        # Blocker 2 regression (both halves):
        # (a) read-only projects.json hides ro-proj; later adding an unrelated
        #     project to projects.json (changing mtime) must keep ro-proj hidden,
        #     while pointing ro-proj to a new path unhides it.
        # (b) already-ACK'd deletion on a runner that knew stale-proj before
        #     deletion still prunes stale-proj even after an unrelated edit to
        #     projects.json bumped its mtime past deletion.created.
        ro_repo = self.h.tmp / "ro-proj2"
        other_repo = self.h.tmp / "other-proj"
        new_ro_repo = self.h.tmp / "ro-proj2-new"
        _init_repo_with_commit(ro_repo)
        _init_repo_with_commit(other_repo)
        _init_repo_with_commit(new_ro_repo)
        ro_dir = self.h.tmp / "ro-dir2"
        ro_dir.mkdir()
        ro_pfile = ro_dir / "projects.json"
        ro_pfile.write_text(json.dumps({
            "projects": [{"name": "ro-proj2", "path": str(ro_repo)}]
        }), encoding="utf-8")
        self.h.cstore.add_project("ro-proj2", str(ro_repo), None, "local", fleet_owned=False)
        self.h.register_runner_heartbeat("node-c", online=True)
        r_c, rhome_c, cdir_c = self.h.make_runner("node-c", projects_path=ro_pfile)
        r_c.reload_projects()
        self.assertIn("ro-proj2", r_c.projects)

        os.chmod(ro_dir, 0o555)
        try:
            self.h.client.delete_project("ro-proj2", "ro-proj2")
            r_c.sync_projects()
            self.assertNotIn("ro-proj2", r_c.projects)
        finally:
            os.chmod(ro_dir, 0o755)

        # Unrelated edit to projects.json (adds other-proj, leaves ro-proj2 untouched)
        ro_pfile.write_text(json.dumps({
            "projects": [
                {"name": "ro-proj2", "path": str(ro_repo)},
                {"name": "other-proj", "path": str(other_repo)},
            ]
        }), encoding="utf-8")
        r_c.reload_projects()
        self.assertNotIn("ro-proj2", r_c.projects)
        self.assertIn("other-proj", r_c.projects)

        # Updating ro-proj2 to a genuinely new path unhides it
        ro_pfile.write_text(json.dumps({
            "projects": [
                {"name": "ro-proj2", "path": str(new_ro_repo)},
                {"name": "other-proj", "path": str(other_repo)},
            ]
        }), encoding="utf-8")
        r_c.reload_projects()
        self.assertIn("ro-proj2", r_c.projects)

        # (b) Pre-deletion known path in projects.json + unrelated edit after deletion
        stale_repo = self.h.tmp / "stale-unrelated"
        _init_repo_with_commit(stale_repo)
        pfile_b = self.h.tmp / "node-b-unrelated.json"
        pfile_b.write_text(json.dumps({
            "projects": [{"name": "staleproj", "path": str(stale_repo)}]
        }), encoding="utf-8")
        self.h.register_runner_heartbeat("node-b", online=True)
        r_b, rhome_b, cdir_b = self.h.make_runner("node-b", projects_path=pfile_b)
        r_b._known_path_seen["staleproj"] = {
            str(stale_repo): {
                "ts": self.h.now - 100.0,
                "fp": runner_mod._repo_fingerprint(str(stale_repo)),
                "id": None,
                "replaced": False,
            }
        }
        r_b._save_deleted_state()

        del_doc = self.h.qstore.delete_project(
            "staleproj", repo_names=["staleproj"], machines=["node-b"],
        )
        self.h.qstore.ack_project_deletion(del_doc["id"], "node-b", status="done", detail="kept")

        # Unrelated edit adds other-proj AFTER deletion timestamp
        pfile_b.write_text(json.dumps({
            "projects": [
                {"name": "staleproj", "path": str(stale_repo)},
                {"name": "other-proj", "path": str(other_repo)},
            ]
        }), encoding="utf-8")
        newer = self.h.now + 100.0
        os.utime(pfile_b, (newer, newer))
        r_b.reload_projects()
        r_b.sync_projects()
        self.assertNotIn("staleproj", r_b.projects)
        self.assertIn("other-proj", r_b.projects)
        self.assertTrue(stale_repo.exists())

    def test_pending_deletion_stripped_per_runner_and_local_recreate_checks_queue_without_file(self):
        # Finding 4: pending deletion on node-c does NOT strip node-a (which is done)
        self.h.qstore.register_project("perrun", "https://github.com/test/perrun")
        del_doc = self.h.qstore.delete_project(
            "perrun", repo_names=["perrun"], machines=["node-a", "node-c"],
        )
        self.h.qstore.ack_project_deletion(del_doc["id"], "node-a", status="done", detail="done")
        self.h.qstore.lease_work("node-c", ["vibe"], projects={"perrun": ["work"], "sandbox": ["work"]})
        self.h.qstore.lease_work("node-a", ["vibe"], projects={"perrun": ["work"], "sandbox": ["work"]})
        runners = {r["runner"]: r for r in self.h.qstore.list_runners()}
        self.assertNotIn("perrun", runners["node-c"]["projects"])
        self.assertIn("perrun", runners["node-a"]["projects"])

        # Finding 5: add_local_project checks queue even if pending_project_deletions.json
        # does not exist (e.g. deletion predates upgrade)
        pfile = cockpit_server._pending_local_deletions_path(self.h.state)
        if pfile and os.path.exists(pfile):
            os.unlink(pfile)
        with self.assertRaises(fleet_cockpit_client.CockpitError) as ctx:
            self.h.client.create_project("perrun", "")
        self.assertEqual(ctx.exception.status, 409)

    def test_offline_or_errored_runner_keeps_same_path_recreated_local_project(self):
        # Claude review regression:
        # 1. Local project created via add_local_project at projects_root/rebornlocal
        #    and observed by runner (persisted _known_path_seen with pre-deletion ts).
        # 2. Runner is offline when project is deleted and dismissed (del_id NOT in
        #    _applied_deletion_ids).
        # 3. add_local_project recreates rebornlocal at the EXACT SAME PATH
        #    (projects_root/rebornlocal), both within <2s of deletion and >10s later.
        # 4. Offline runner returns (and restarts) -> must KEEP the recreated live
        #    project in projects.json and serve it, and retire del_id.
        # 5. A later second deletion while offline WITHOUT recreation DOES prune it.
        created = self.h.client.create_project("rebornlocal", "")
        same_path = Path(created["repo"])
        self.assertTrue(same_path.exists())

        rhome = self.h.tmp / "rhome-samepath-offline"
        cdir = self.h.tmp / "cdir-samepath-offline"
        rhome.mkdir(parents=True, exist_ok=True)
        cdir.mkdir(parents=True, exist_ok=True)
        self.h.register_runner_heartbeat("node-b", online=True)
        r_b = _make_runner_instance(
            rhome, cdir, self.h.queue_url, self.h.runner_tokens["node-b"],
            projects=runner_mod._load_projects(self.h.runner_projects_file),
            projects_path=self.h.runner_projects_file,
        )
        # Pin seen timestamp strictly before deletion timestamp
        abs_same = os.path.abspath(str(same_path))
        r_b._known_path_seen["rebornlocal"][abs_same]["ts"] = self.h.now - 100.0
        r_b._save_deleted_state()

        # Runner goes offline; delete project and dismiss node-b
        res = self.h.client.delete_project("rebornlocal", "rebornlocal")
        del_id = res["deletion"]["id"]
        for mname in list((res["deletion"].get("machines") or {}).keys()):
            self.h.qstore.ack_project_deletion(del_id, mname, status="done", detail="dismissed")
        self.assertFalse(same_path.exists())

        # Recreate via add_local_project at the EXACT SAME PATH right away (within 0.5s!)
        recreated = self.h.client.create_project("rebornlocal", "")
        self.assertEqual(os.path.realpath(recreated["repo"]), os.path.realpath(str(same_path)))
        # Set projects.json mtime just 0.5s after del_created (inside old +2s window!)
        os.utime(self.h.runner_projects_file, (self.h.now + 0.5, self.h.now + 0.5))

        # Runner restarts and comes back online
        r_b2 = _make_runner_instance(
            rhome, cdir, self.h.queue_url, self.h.runner_tokens["node-b"],
            projects=runner_mod._load_projects(self.h.runner_projects_file),
            projects_path=self.h.runner_projects_file,
        )
        r_b2._wall_clock = lambda: self.h.now + 1.0
        r_b2.reload_projects()
        r_b2.sync_projects()
        self.assertIn("rebornlocal", r_b2.projects)
        self.assertIn(del_id, r_b2._applied_deletion_ids)
        doc = json.loads(self.h.runner_projects_file.read_text(encoding="utf-8"))
        self.assertIn("rebornlocal", [p["name"] for p in doc["projects"]])

        # A second deletion while runner is offline WITHOUT recreation DOES prune it
        # (even if an unrelated edit bumps projects.json mtime).
        self.h.now += 200.0
        r_b2._known_path_seen["rebornlocal"][abs_same]["ts"] = self.h.now - 50.0
        r_b2._save_deleted_state()
        d2 = self.h.qstore.delete_project(
            "rebornlocal", repo_names=["rebornlocal"], machines=["node-b"],
        )
        self.h.qstore.ack_project_deletion(d2["id"], "node-b", status="done", detail="dismissed")
        other = self.h.tmp / "other-after-d2"
        _init_repo_with_commit(other)
        cockpit_server.append_runner_project(str(self.h.runner_projects_file), "otherafterd2", str(other))
        os.utime(self.h.runner_projects_file, (self.h.now + 50.0, self.h.now + 50.0))

        r_b3 = _make_runner_instance(
            rhome, cdir, self.h.queue_url, self.h.runner_tokens["node-b"],
            projects=runner_mod._load_projects(self.h.runner_projects_file),
            projects_path=self.h.runner_projects_file,
        )
        r_b3.reload_projects()
        r_b3.sync_projects()
        self.assertNotIn("rebornlocal", r_b3.projects)
        self.assertIn("otherafterd2", r_b3.projects)

    def test_errored_deletion_then_dismiss_and_same_path_recreate_keeps_local_project(self):
        # Runner online when deletion errors (del_id NOT in _applied_deletion_ids,
        # _known_path_seen keeps pre-deletion record) -> dismissed -> recreated at
        # exact same path -> runner reloads & syncs -> must KEEP recreated project.
        created = self.h.client.create_project("errreborn", "")
        same_path = Path(created["repo"])
        abs_same = os.path.abspath(str(same_path))

        self.h.register_runner_heartbeat("node-c", online=True)
        r_c, rhome_c, cdir_c = self.h.make_runner("node-c", projects_path=self.h.runner_projects_file)
        r_c.reload_projects()
        r_c._known_path_seen["errreborn"][abs_same]["ts"] = self.h.now - 100.0
        r_c._save_deleted_state()

        # Force worktree cleanup error during _apply_project_deletions
        orig_cleanup = r_c._cleanup_work_for_project
        r_c._cleanup_work_for_project = lambda rname, paths: (0, ["simulated EPERM"])
        try:
            res = self.h.client.delete_project("errreborn", "errreborn")
            del_id = res["deletion"]["id"]
            r_c.sync_projects()
        finally:
            r_c._cleanup_work_for_project = orig_cleanup
        self.assertNotIn(del_id, r_c._applied_deletion_ids)
        self.assertIn("errreborn", r_c._known_path_seen)

        # Operator dismisses errored deletion; intermediate reload runs while absent
        for mname in list((res["deletion"].get("machines") or {}).keys()):
            self.h.qstore.ack_project_deletion(del_id, mname, status="done", detail="dismissed")
        r_c.reload_projects()

        # Recreate at exact same path within 1 second of deletion
        self.h.client.create_project("errreborn", "")
        os.utime(self.h.runner_projects_file, (self.h.now + 0.5, self.h.now + 0.5))
        r_c.reload_projects()
        r_c._last_sync = None
        r_c.sync_projects()
        self.assertIn("errreborn", r_c.projects)
        self.assertIn(del_id, r_c._applied_deletion_ids)
        doc = json.loads(self.h.runner_projects_file.read_text(encoding="utf-8"))
        self.assertIn("errreborn", [p["name"] for p in doc["projects"]])

    def test_manual_same_path_recreate_without_instance_id_and_readonly_same_path_unhide(self):
        # (a) Manual same-path recreation (rm -rf + git init, no instance_id) while
        #     runner was offline and deletion dismissed -> fingerprint change keeps it.
        # (b) Legacy float-only known_path_seen upgraded from old schema does NOT
        #     falsely prune a newer projects.json entry.
        # (c) Read-only projects.json hides ro-same; restoring permissions and
        #     recreating the repo at the SAME path unhides it.
        man_path = self.h.tmp / "manual-samepath"
        _init_repo_with_commit(man_path)
        pfile = self.h.tmp / "manual-samepath-projects.json"
        pfile.write_text(json.dumps({
            "projects": [{"name": "mansame", "path": str(man_path)}]
        }), encoding="utf-8")
        self.h.register_runner_heartbeat("node-b", online=True)
        r_b, rhome_b, cdir_b = self.h.make_runner("node-b", projects_path=pfile)
        r_b.reload_projects()
        r_b._known_path_seen["mansame"][str(man_path)]["ts"] = self.h.now - 100.0
        r_b._save_deleted_state()

        d1 = self.h.qstore.delete_project("mansame", repo_names=["mansame"], machines=["node-b"])
        self.h.qstore.ack_project_deletion(d1["id"], "node-b", status="done", detail="dismissed")

        # Recreate repo manually at the exact same path (no instance_id!)
        import shutil
        shutil.rmtree(man_path)
        _init_repo_with_commit(man_path, content="brand new repo\n")
        pfile.write_text(json.dumps({
            "projects": [{"name": "mansame", "path": str(man_path)}]
        }), encoding="utf-8")
        os.utime(pfile, (self.h.now + 30.0, self.h.now + 30.0))

        r_b2 = _make_runner_instance(
            rhome_b, cdir_b, self.h.queue_url, self.h.runner_tokens["node-b"],
            projects=runner_mod._load_projects(pfile),
            projects_path=pfile,
        )
        r_b2.reload_projects()
        r_b2.sync_projects()
        self.assertIn("mansame", r_b2.projects)

        # (b) Legacy float-only deleted_projects.json schema upgrade
        leg_path = self.h.tmp / "legacy-samepath"
        _init_repo_with_commit(leg_path)
        leg_pfile = self.h.tmp / "legacy-samepath-projects.json"
        leg_pfile.write_text(json.dumps({
            "projects": [{"name": "legsame", "path": str(leg_path)}]
        }), encoding="utf-8")
        os.utime(leg_pfile, (self.h.now + 60.0, self.h.now + 60.0))
        d2 = self.h.qstore.delete_project("legsame", repo_names=["legsame"], machines=["node-c"])
        self.h.qstore.ack_project_deletion(d2["id"], "node-c", status="done", detail="dismissed")
        leg_home = self.h.tmp / "rhome-legacy-float"
        leg_cdir = self.h.tmp / "cdir-legacy-float"
        leg_home.mkdir()
        leg_cdir.mkdir()
        (leg_home / "deleted_projects.json").write_text(json.dumps({
            "applied_ids": [],
            "hidden_mtimes": {},
            "hidden_paths": {},
            "known_path_seen": {"legsame": {str(leg_path): self.h.now - 100.0}},
        }), encoding="utf-8")
        r_leg = _make_runner_instance(
            leg_home, leg_cdir, self.h.queue_url, self.h.runner_tokens["node-c"],
            projects=runner_mod._load_projects(leg_pfile),
            projects_path=leg_pfile,
        )
        r_leg._wall_clock = lambda: self.h.now + 70.0
        r_leg.reload_projects()
        r_leg.sync_projects()
        self.assertIn("legsame", r_leg.projects)
        # After surviving its first post-upgrade sync, ts is stamped so a FUTURE
        # deletion + unrelated projects.json edit still prunes it!
        self.assertIsNotNone(r_leg._known_path_seen["legsame"][str(leg_path)]["ts"])
        self.h.now += 200.0
        d3 = self.h.qstore.delete_project("legsame", repo_names=["legsame"], machines=["node-c"])
        self.h.qstore.ack_project_deletion(d3["id"], "node-c", status="done", detail="dismissed")
        other_leg = self.h.tmp / "other-leg"
        _init_repo_with_commit(other_leg)
        leg_pfile.write_text(json.dumps({
            "projects": [
                {"name": "legsame", "path": str(leg_path)},
                {"name": "otherleg", "path": str(other_leg)},
            ]
        }), encoding="utf-8")
        os.utime(leg_pfile, (self.h.now + 50.0, self.h.now + 50.0))
        r_leg.reload_projects()
        r_leg._last_sync = None
        r_leg.sync_projects()
        self.assertNotIn("legsame", r_leg.projects)
        self.assertIn("otherleg", r_leg.projects)

        # (c) Read-only projects.json hides ro-same; same-path recreation unhides it
        ro_dir = self.h.tmp / "ro-same-dir"
        ro_dir.mkdir()
        ro_repo = self.h.tmp / "ro-same-repo"
        _init_repo_with_commit(ro_repo)
        ro_pfile = ro_dir / "projects.json"
        ro_pfile.write_text(json.dumps({
            "projects": [{"name": "rosame", "path": str(ro_repo)}]
        }), encoding="utf-8")
        self.h.cstore.add_project("rosame", str(ro_repo), None, "local", fleet_owned=False)
        self.h.register_runner_heartbeat("node-a", online=True)
        r_ro, _rh, _cd = self.h.make_runner("node-a", projects_path=ro_pfile)
        r_ro.reload_projects()
        self.assertIn("rosame", r_ro.projects)
        os.chmod(ro_dir, 0o555)
        try:
            self.h.client.delete_project("rosame", "rosame")
            r_ro.sync_projects()
            self.assertNotIn("rosame", r_ro.projects)
        finally:
            os.chmod(ro_dir, 0o755)
        # Recreate repo at the SAME path -> unhides automatically!
        shutil.rmtree(ro_repo)
        _init_repo_with_commit(ro_repo, content="reborn\n")
        r_ro.reload_projects()
        self.assertIn("rosame", r_ro.projects)

    def test_slow_clone_in_sync_projects_does_not_block_reload_projects(self):
        # 1455636 review finding regression: _sync_projects_once must release
        # _projects_op_lock while _clone_project runs clone_fn so pool workers
        # calling reload_projects() on lease never stall behind a slow clone.
        self.h.qstore.register_project("slowclone", "https://github.com/test/slowclone")
        r_a, _rh, _cd = self.h.make_runner("node-a", projects_path=self.h.runner_projects_file)
        started = threading.Event()
        release = threading.Event()

        def slow_clone(url, dest):
            started.set()
            release.wait(timeout=5.0)
            _init_repo_with_commit(dest)
            return True

        r_a.clone_fn = slow_clone
        sync_thread = threading.Thread(target=r_a.sync_projects, daemon=True)
        sync_thread.start()
        self.assertTrue(started.wait(timeout=3.0), "clone_fn did not start")

        reload_done = threading.Event()

        def do_reload():
            r_a.reload_projects()
            reload_done.set()

        t_reload = threading.Thread(target=do_reload, daemon=True)
        t_reload.start()
        try:
            self.assertTrue(
                reload_done.wait(timeout=2.0),
                "reload_projects() blocked while _clone_project was in flight",
            )
        finally:
            release.set()
            sync_thread.join(timeout=5.0)
            t_reload.join(timeout=2.0)
        self.assertIn("slowclone", r_a.projects)

        # Deletion applied while a clone is in flight must discard the clone
        # and never resurrect the deleted project on disk or in projects.auto.json.
        self.h.qstore.register_project("delmidclone", "https://github.com/test/delmidclone")
        started2 = threading.Event()
        release2 = threading.Event()

        def slow_clone_del(url, dest):
            started2.set()
            release2.wait(timeout=5.0)
            _init_repo_with_commit(dest)
            return True

        r_a.clone_fn = slow_clone_del
        r_a._last_sync = None
        sync_t2 = threading.Thread(target=r_a.sync_projects, daemon=True)
        sync_t2.start()
        self.assertTrue(started2.wait(timeout=3.0), "second clone_fn did not start")
        try:
            del_doc = self.h.qstore.delete_project(
                "delmidclone", repo_names=["delmidclone"], machines=["node-a"],
            )
            r_a._apply_project_deletions([del_doc])
            self.assertIn(del_doc["id"], r_a._applied_deletion_ids)
        finally:
            release2.set()
            sync_t2.join(timeout=5.0)
        self.assertNotIn("delmidclone", r_a.projects)
        self.assertFalse((_cd / "delmidclone").exists())
        auto_doc = json.loads((_rh / "projects.auto.json").read_text(encoding="utf-8"))
        self.assertNotIn("delmidclone", [p["name"] for p in auto_doc.get("projects", [])])


if __name__ == "__main__":
    unittest.main()
