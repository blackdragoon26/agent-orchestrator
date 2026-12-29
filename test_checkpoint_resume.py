"""End-to-end tests for core worker checkpoint capture, delivery, and resume.

Run from the repo root:
    python3 -m unittest test_checkpoint_resume test_runner.CancelConfirmRunnerTest
"""

import base64
import hashlib
import io
import json
import os
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import nullcontext, redirect_stderr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import queue_server
import runner
from queue_store import QueueStore


def _sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _git(cwd, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_AUTHOR_NAME="test",
        GIT_AUTHOR_EMAIL="test@example.invalid",
        GIT_COMMITTER_NAME="test",
        GIT_COMMITTER_EMAIL="test@example.invalid",
    )
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class CheckpointE2EBase(unittest.TestCase):
    """Real QueueHTTPServer + real QueueStore + real Runner instances + git repo."""

    LEASE_SECONDS = 60

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(os.path.realpath(tmp.name))

        # Git repository for project "sandbox"
        self.repo = self.tmp / "sandbox"
        self.repo.mkdir()
        _git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "README.md").write_text("base\n", encoding="utf-8")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-qm", "init")
        self.base = _git(self.repo, "rev-parse", "HEAD")

        # Excluded directory for guardrail refusal tests
        self.forbidden = self.tmp / "forbidden"
        self.forbidden.mkdir()
        (self.forbidden / "secret.txt").write_text("top-secret\n", encoding="utf-8")
        self.excl_file = self.tmp / "excl.json"
        self.excl_file.write_text(
            json.dumps({"paths": [str(self.forbidden)], "processes": []}),
            encoding="utf-8",
        )
        env_patch = mock.patch.dict(
            os.environ,
            {
                "FLEET_EXCLUSIONS": str(self.excl_file),
                "FLEET_COOLDOWN": "600",
            },
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)

        # In-process QueueStore + QueueHTTPServer
        self.qhome = self.tmp / "queue-home"
        self.qhome.mkdir()
        self.notes_home = self.tmp / "notes-home"
        self.notes_home.mkdir()
        self.store = QueueStore(str(self.qhome / "queue.db"))

        self.sub_tok = "tok-sub-" + secrets.token_hex(8)
        self.tok_a = "tok-a-" + secrets.token_hex(8)
        self.tok_b = "tok-b-" + secrets.token_hex(8)
        self.tok_rev = "tok-rev-" + secrets.token_hex(8)
        entries = [
            (_sha256(self.sub_tok), "submit", None),
            (_sha256(self.tok_a), "runner", "runner-a"),
            (_sha256(self.tok_b), "runner", "runner-b"),
            (_sha256(self.tok_rev), "runner", "runner-rev"),
        ]
        self.httpd = queue_server.QueueHTTPServer(
            ("127.0.0.1", 0),
            queue_server.Handler,
            self.store,
            entries,
            self.LEASE_SECONDS,
            30.0,
            60.0,
            notes_home=str(self.notes_home),
        )
        self.url = "http://127.0.0.1:%d" % self.httpd.server_port
        self._srv_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._srv_thread.start()
        self.addCleanup(self._stop_server)

        self.ledger_file = self.tmp / "ledger.jsonl"

    def _stop_server(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def write_adapter(self, name, body):
        script = self.tmp / f"{name}.sh"
        script.write_text("#!/usr/bin/env bash\nset -u\ncd \"$1\"\n" + body + "\n", encoding="utf-8")
        script.chmod(0o755)
        return script

    def make_runner(self, name, token, providers, adapters, reviews=None,
                    heartbeat=0.5, idle=0.2, url=None):
        home = self.tmp / f"home-{name}"
        home.mkdir(parents=True, exist_ok=True)
        args = SimpleNamespace(
            queue=url or self.url,
            token=token,
            providers=list(providers),
            adapters=dict(adapters),
            reviews=dict(reviews or {}),
            home=str(home),
            heartbeat=heartbeat,
            idle=idle,
            pool=1,
            arch=None,
            tags=[],
            opt_in_tags=[],
            roles=None,
            auth_checks={},
            projects={
                "sandbox": {
                    "path": str(self.repo),
                    "roles": ["work", "review"],
                    "acceptance_prefix": None,
                }
            },
            projects_path=None,
            allowed_remotes=None,
            clone_dir=str(home / "clones"),
            _defer_auto_load=True,
        )
        r = runner.Runner(args)
        r.sleep = lambda _s: None
        return r

    def read_ledger(self):
        if not self.ledger_file.exists():
            return []
        return [
            line.strip()
            for line in self.ledger_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def apply_task_patch(self, task_id):
        patch = self.store.get_patch(task_id)
        self.assertIsNotNone(patch, f"task {task_id} has no stored patch")
        check = self.tmp / f"verify-{task_id}-{secrets.token_hex(4)}"
        _git(self.tmp, "clone", "-q", str(self.repo), str(check))
        _git(check, "checkout", "-q", "--detach", self.base)
        pf = self.tmp / f"patch-{secrets.token_hex(4)}.patch"
        pf.write_bytes(patch)
        _git(check, "apply", "--index", "--binary", str(pf))
        return check

    def latest_prompt(self, runner_obj):
        prompts = sorted(
            (Path(runner_obj.home) / "attempts").glob("worker_*/prompt.txt"),
            key=lambda p: p.stat().st_mtime_ns,
        )
        self.assertTrue(prompts, "no prompt.txt recorded")
        return prompts[-1].read_text(encoding="utf-8")


class QuotaTimeoutGuardE2ETest(CheckpointE2EBase):
    """Tests 1, 2, and 3: quota resume, timeout/guard resume, and escalation."""

    def test_1_quota_checkpoint_resumes_across_runners_and_providers(self):
        adapter_a = self.write_adapter(
            "claude_quota",
            f"""
if [ ! -f part1.txt ]; then
    echo "from-part1" > part1.txt
    echo "step1" >> "{self.ledger_file}"
fi
echo "You have hit your usage limit." >&2
exit 1
""",
        )
        adapter_b = self.write_adapter(
            "vibe_resume",
            f"""
if [ ! -f part1.txt ]; then
    echo "step1" >> "{self.ledger_file}"
    echo "from-part1-redo" > part1.txt
fi
echo "from-part2" > part2.txt
echo "step2" >> "{self.ledger_file}"
""",
        )
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="create part1.txt and part2.txt",
            paths="part1.txt part2.txt",
            task_id="t_quota",
        )

        ra = self.make_runner("a", self.tok_a, ["claude"], {"claude": adapter_a})
        rb = self.make_runner("b", self.tok_b, ["vibe"], {"vibe": adapter_b})

        self.assertEqual(ra.run(once=True), 0)
        task_mid = self.store.get_task("t_quota")
        self.assertEqual(task_mid["status"], "queued")
        self.assertTrue(task_mid["has_checkpoint"])
        self.assertEqual(task_mid["checkpoint_reason"], "quota_limit")
        self.assertEqual(task_mid["checkpoint_runner"], "runner-a")
        self.assertEqual(task_mid["checkpoint_provider"], "claude")
        self.assertTrue(self.store.benched("claude"))

        self.assertEqual(rb.run(once=True), 0)
        task_end = self.store.get_task("t_quota")
        self.assertEqual(task_end["status"], "review_pending")
        self.assertEqual(self.read_ledger(), ["step1", "step2"])

        prompt_b = self.latest_prompt(rb)
        self.assertIn("CONTINUING FROM SAVED CHECKPOINT", prompt_b)

        check = self.apply_task_patch("t_quota")
        self.assertEqual((check / "part1.txt").read_text(encoding="utf-8").strip(), "from-part1")
        self.assertEqual((check / "part2.txt").read_text(encoding="utf-8").strip(), "from-part2")

    def test_2_timeout_and_guard_checkpoint_while_exit_0_deadline_goes_to_review(self):
        # (a) Timeout (124) -> Run 2 skips step 1
        adapter_timeout = self.write_adapter(
            "timeout_step",
            f"""
if [ ! -f part1.txt ]; then
    echo "p1" > part1.txt
    echo "step1" >> "{self.ledger_file}"
    sleep 10
fi
echo "p2" > part2.txt
echo "step2" >> "{self.ledger_file}"
""",
        )
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="two steps timeout",
            paths="part1.txt part2.txt",
            work_limit=2,
            task_id="t_to",
        )
        ra = self.make_runner("to", self.tok_a, ["vibe"], {"vibe": adapter_timeout})
        self.assertEqual(ra.run(once=True), 0)
        t1 = self.store.get_task("t_to")
        self.assertEqual(t1["status"], "queued")
        self.assertEqual(t1["checkpoint_reason"], "timeout")
        self.assertEqual(t1["attempts"][0]["status"], "checkpointed")
        self.assertEqual(t1["attempts"][0]["exit_code"], 124)

        self.assertEqual(ra.run(once=True), 0)
        self.assertEqual(self.store.get_task("t_to")["status"], "review_pending")
        self.assertEqual(self.read_ledger(), ["step1", "step2"])

        # (b) Runaway guard (exit 1 + guard line) -> Run 2 skips step 1
        self.ledger_file.unlink()
        adapter_guard = self.write_adapter(
            "guard_step",
            f"""
if [ ! -f part1.txt ]; then
    echo "g1" > part1.txt
    echo "step1" >> "{self.ledger_file}"
    echo "stopped at runaway safety guard (99999 tokens)" >&2
    exit 1
fi
echo "g2" > part2.txt
echo "step2" >> "{self.ledger_file}"
""",
        )
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="two steps guard",
            paths="part1.txt part2.txt",
            task_id="t_guard",
        )
        rg = self.make_runner("guard", self.tok_a, ["vibe"], {"vibe": adapter_guard})
        self.assertEqual(rg.run(once=True), 0)
        tg = self.store.get_task("t_guard")
        self.assertEqual(tg["status"], "queued")
        self.assertEqual(tg["checkpoint_reason"], "runaway_guard")

        self.assertEqual(rg.run(once=True), 0)
        self.assertEqual(self.store.get_task("t_guard")["status"], "review_pending")
        self.assertEqual(self.read_ledger(), ["step1", "step2"])

        # (c) exit 0 + "Stopped: deadline" in stdout -> review_pending (NOT checkpoint)
        adapter_ok_deadline = self.write_adapter(
            "ok_deadline",
            """
echo "done" > ok.txt
echo "Stopped: deadline mentioned in summary"
exit 0
""",
        )
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="mentions deadline on clean exit",
            paths="ok.txt",
            task_id="t_ok_dl",
        )
        rok = self.make_runner("okdl", self.tok_a, ["vibe"], {"vibe": adapter_ok_deadline})
        self.assertEqual(rok.run(once=True), 0)
        tok = self.store.get_task("t_ok_dl")
        self.assertEqual(tok["status"], "review_pending")
        self.assertFalse(tok["has_checkpoint"])

    def test_3_never_finishing_escalates_on_no_progress_and_second_non_infra_stop(self):
        # (a) No-progress timeout (124) -> immediately escalated
        adapter_stuck = self.write_adapter(
            "stuck",
            """
echo "just talking without editing anything"
sleep 10
""",
        )
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="stuck task",
            work_limit=2,
            task_id="t_noprog",
        )
        r = self.make_runner("stuck", self.tok_a, ["vibe"], {"vibe": adapter_stuck})
        self.assertEqual(r.run(once=True), 0)
        t = self.store.get_task("t_noprog")
        self.assertEqual(t["status"], "escalated")
        self.assertEqual(t["attempts"][0]["exit_code"], 124)

        # (b) Run 1 part1.txt+124 -> queued; Run 2 part2.txt+124 -> saves BOTH + escalated; no 3rd lease
        adapter_slow = self.write_adapter(
            "slow_two",
            """
if [ ! -f part1.txt ]; then
    echo "one" > part1.txt
    exit 124
fi
echo "two" > part2.txt
exit 124
""",
        )
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="two stops never finishes",
            paths="part1.txt part2.txt",
            task_id="t_twostop",
        )
        r2 = self.make_runner("slow", self.tok_a, ["vibe"], {"vibe": adapter_slow})
        self.assertEqual(r2.run(once=True), 0)
        t_after_1 = self.store.get_task("t_twostop")
        self.assertEqual(t_after_1["status"], "queued")
        self.assertEqual(t_after_1["checkpoint_count"], 1)

        self.assertEqual(r2.run(once=True), 0)
        t_after_2 = self.store.get_task("t_twostop")
        self.assertEqual(t_after_2["status"], "escalated")
        self.assertEqual(t_after_2["checkpoint_count"], 2)

        # Verify stored checkpoint patch contains BOTH part1.txt and part2.txt
        lease_check = self.store.lease_work("runner-b", ["vibe"])
        self.assertIsNone(lease_check, "escalated task must not be leased a 3rd time")
        with self.store._transaction() as db:
            cp_patch = bytes(
                db.execute(
                    "SELECT checkpoint_patch FROM tasks WHERE id = ?", ("t_twostop",)
                ).fetchone()["checkpoint_patch"]
            ).decode("utf-8")
        self.assertIn("part1.txt", cp_patch)
        self.assertIn("part2.txt", cp_patch)


class ReportCheckpointE2ETest(CheckpointE2EBase):
    """Test 4: Report multi-stop merge & empty-stdout guard."""

    def test_4a_report_multi_stop_preserves_each_section_exactly_once(self):
        state_file = self.tmp / "rep_step"
        adapter_a = self.write_adapter(
            "rep_quota",
            f"""
echo "step1" >> "{self.ledger_file}"
echo "SECTION 1"
echo "You have hit your usage limit." >&2
exit 1
""",
        )
        adapter_b = self.write_adapter(
            "rep_resumed",
            f"""
if [ ! -f "{state_file}" ]; then
    touch "{state_file}"
    echo "step2" >> "{self.ledger_file}"
    echo "SECTION 2"
    exit 124
fi
echo "step3" >> "{self.ledger_file}"
echo "SECTION 3"
exit 0
""",
        )
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="produce 3-section report",
            mode="report",
            task_id="t_rep",
        )
        ra = self.make_runner("ra", self.tok_a, ["claude"], {"claude": adapter_a})
        rb = self.make_runner("rb", self.tok_b, ["vibe"], {"vibe": adapter_b})

        self.assertEqual(ra.run(once=True), 0)
        self.assertEqual(self.store.get_task("t_rep")["status"], "queued")

        self.assertEqual(rb.run(once=True), 0)
        self.assertEqual(self.store.get_task("t_rep")["status"], "queued")

        # Verify Run 3 prompt tells worker to print ONLY remaining sections and shows saved output
        self.assertEqual(rb.run(once=True), 0)
        prompt_3 = self.latest_prompt(rb)
        self.assertIn("SECTION 1", prompt_3)
        self.assertIn("SECTION 2", prompt_3)
        self.assertIn("ONLY the remaining sections", prompt_3)

        task = self.store.get_task("t_rep")
        self.assertEqual(task["status"], "done")
        self.assertEqual(self.read_ledger(), ["step1", "step2", "step3"])
        report = task["report"]
        self.assertEqual(report.count("SECTION 1"), 1, report)
        self.assertEqual(report.count("SECTION 2"), 1, report)
        self.assertEqual(report.count("SECTION 3"), 1, report)
        self.assertLess(report.index("SECTION 1"), report.index("SECTION 2"))
        self.assertLess(report.index("SECTION 2"), report.index("SECTION 3"))

    def test_4b_empty_stdout_with_quota_stderr_never_completes_as_done(self):
        adapter_a = self.write_adapter(
            "rep_empty_quota",
            """
echo "You have hit your usage limit." >&2
exit 1
""",
        )
        adapter_b = self.write_adapter(
            "rep_empty_ok",
            """
exit 0
""",
        )
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="empty report guard",
            mode="report",
            task_id="t_rep_empty",
        )
        ra = self.make_runner("ra2", self.tok_a, ["claude"], {"claude": adapter_a})
        rb = self.make_runner("rb2", self.tok_b, ["vibe"], {"vibe": adapter_b})

        self.assertEqual(ra.run(once=True), 0)
        # Ensure quota stderr was NOT written into checkpoint_report
        with self.store._transaction() as db:
            cp_rep = db.execute(
                "SELECT checkpoint_report FROM tasks WHERE id = ?", ("t_rep_empty",)
            ).fetchone()["checkpoint_report"]
        self.assertEqual(cp_rep, "")

        self.assertEqual(rb.run(once=True), 0)
        task = self.store.get_task("t_rep_empty")
        self.assertNotEqual(task["status"], "done")
        self.assertEqual(task["status"], "rejected")
        self.assertEqual(task["report"], "")

    def test_report_acceptance_timeout_posts_checkpoint(self):
        adapter = self.write_adapter("rep_acc_to", 'echo "PARTIAL REPORT"')
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="report with slow acceptance",
            mode="report",
            acceptance="sleep 10",
            work_limit=2,
            task_id="t_rep_accto",
        )
        r = self.make_runner("accto", self.tok_a, ["vibe"], {"vibe": adapter})
        self.assertEqual(r.run(once=True), 0)
        task = self.store.get_task("t_rep_accto")
        self.assertEqual(task["status"], "queued")
        self.assertEqual(task["checkpoint_reason"], "acceptance_timeout")


class LostLeaseAndFlushE2ETest(CheckpointE2EBase):
    """Tests 5 and 6: Lost lease (409) uncontested/contested & expired bench_until flush."""

    LEASE_SECONDS = 2

    def test_5_lost_lease_uncontested_resumes_and_contested_keeps_result(self):
        # (a) Uncontested lost lease: lease expires while heartbeat is paused,
        # expire_leases marks it ambiguous, next heartbeat gets 409 -> runner captures
        # checkpoint and posts /checkpoint (uncontested -> 200 -> queued -> resumes).
        ready = self.tmp / "uncontested.ready"
        adapter_a = self.write_adapter(
            "lost_a",
            f"""
echo "saved-before-409" > part1.txt
touch "{ready}"
sleep 30
""",
        )
        adapter_b = self.write_adapter(
            "lost_b",
            """
test -f part1.txt
echo "finished" > part2.txt
""",
        )
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="lost lease uncontested",
            paths="part1.txt part2.txt",
            task_id="t_uncontested",
        )
        ra = self.make_runner("la", self.tok_a, ["vibe"], {"vibe": adapter_a}, heartbeat=0.2)
        orig_post = ra.post
        allow_hb = threading.Event()

        def gated_post(path, payload):
            if path.endswith("/heartbeat"):
                # Hold heartbeats until lease has expired and been swept
                allow_hb.wait(timeout=10)
            return orig_post(path, payload)

        ra.post = gated_post
        t = threading.Thread(target=lambda: ra.run(once=True), daemon=True)
        t.start()
        deadline = time.time() + 15
        while not ready.exists() and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(ready.exists())
        # Wait past LEASE_SECONDS so expire_leases marks attempt ambiguous
        time.sleep(self.LEASE_SECONDS + 0.5)
        self.store.expire_leases()
        allow_hb.set()
        t.join(timeout=15)
        self.assertFalse(t.is_alive())

        task_mid = self.store.get_task("t_uncontested")
        self.assertEqual(task_mid["status"], "queued")
        self.assertTrue(task_mid["has_checkpoint"])
        self.assertEqual(task_mid["checkpoint_reason"], "lease_expired")

        rb = self.make_runner("lb", self.tok_b, ["vibe"], {"vibe": adapter_b}, heartbeat=0.5)
        self.assertEqual(rb.run(once=True), 0)
        self.assertEqual(self.store.get_task("t_uncontested")["status"], "review_pending")
        check = self.apply_task_patch("t_uncontested")
        self.assertEqual((check / "part1.txt").read_text(encoding="utf-8").strip(), "saved-before-409")
        self.assertEqual((check / "part2.txt").read_text(encoding="utf-8").strip(), "finished")

        # (b) Contested lost lease: another runner leases the task before runner-a's
        # heartbeat gets 409 -> /checkpoint returns 409 -> kept in kept_results/.
        ready2 = self.tmp / "contested.ready"
        adapter_c = self.write_adapter(
            "lost_c",
            f"""
echo "contested-work" > contested.txt
touch "{ready2}"
sleep 30
""",
        )
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="lost lease contested",
            paths="contested.txt",
            task_id="t_contested",
        )
        rc_runner = self.make_runner("lc", self.tok_a, ["vibe"], {"vibe": adapter_c}, heartbeat=0.2)
        orig_post2 = rc_runner.post
        allow_hb2 = threading.Event()

        def gated_post2(path, payload):
            if path.endswith("/heartbeat"):
                allow_hb2.wait(timeout=10)
            return orig_post2(path, payload)

        rc_runner.post = gated_post2
        t2 = threading.Thread(target=lambda: rc_runner.run(once=True), daemon=True)
        t2.start()
        deadline = time.time() + 15
        while not ready2.exists() and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(ready2.exists())
        time.sleep(self.LEASE_SECONDS + 0.5)
        self.store.expire_leases()
        # Runner B takes over the task (creating a later attempt row!)
        takeover = self.store.lease_work("runner-b", ["vibe"])
        self.assertIsNotNone(takeover)
        self.assertEqual(takeover["task_id"], "t_contested")
        allow_hb2.set()
        t2.join(timeout=15)
        self.assertFalse(t2.is_alive())

        kept_files = sorted((Path(rc_runner.home) / "kept_results").glob("worker_*.json"))
        self.assertEqual(len(kept_files), 1, kept_files)
        doc = json.loads(kept_files[0].read_text(encoding="utf-8"))
        self.assertTrue(doc["path"].endswith("/checkpoint"))
        self.assertEqual(doc["payload"]["reason"], "lease_expired")
        patch_bytes = base64.b64decode(doc["payload"]["patch_b64"])
        self.assertIn(b"contested-work", patch_bytes)

    def test_6_expired_bench_until_on_flush_drops_deadline_and_resumes(self):
        # (a) Spooled /checkpoint with expired bench_until -> drops bench_until -> 200 -> resumes
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="expired bench checkpoint",
            paths="part1.txt part2.txt",
            task_id="t_exp_cp",
        )
        lease = self.store.lease_work("runner-a", ["claude"])
        # Build a valid real git patch for part1.txt
        wt = self.tmp / "mkpatch"
        _git(self.tmp, "clone", "-q", str(self.repo), str(wt))
        (wt / "part1.txt").write_text("from-spooled\n", encoding="utf-8")
        _git(wt, "add", "-A")
        patch = subprocess.run(
            ["git", "-C", str(wt), "diff", "--cached", "--binary", "--no-renames", self.base],
            check=True, capture_output=True,
        ).stdout
        tree_id = _git(wt, "write-tree")
        digest = hashlib.sha256(patch).hexdigest()

        ra = self.make_runner("exp_a", self.tok_a, ["claude"], {"claude": self.write_adapter("noop", "true")})
        spool_dir = Path(ra.home) / "pending_results"
        spool_dir.mkdir(parents=True, exist_ok=True)
        spool_file = spool_dir / (lease["attempt_id"] + ".json")
        spool_file.write_text(
            json.dumps({
                "path": "/v1/attempts/%s/checkpoint" % lease["attempt_id"],
                "payload": {
                    "patch_b64": base64.b64encode(patch).decode("ascii"),
                    "digest": digest,
                    "tree_id": tree_id,
                    "report": "",
                    "reason": "quota_limit",
                    "exit_code": 1,
                    "dropped_files": [],
                    "bench_until": time.time() - 120.0,  # EXPIRED!
                },
                "delivery_tries": 1,
                "next_retry_at": 0.0,
            }),
            encoding="utf-8",
        )

        err = io.StringIO()
        with redirect_stderr(err):
            ra._flush_pending_results()
        self.assertFalse(spool_file.exists(), err.getvalue())
        self.assertEqual(self.store.get_task("t_exp_cp")["status"], "queued")
        self.assertTrue(self.store.get_task("t_exp_cp")["has_checkpoint"])

        # Now runner-b resumes and finishes
        adapter_b = self.write_adapter("exp_b", 'test -f part1.txt && echo done > part2.txt')
        rb = self.make_runner("exp_b", self.tok_b, ["vibe"], {"vibe": adapter_b})
        self.assertEqual(rb.run(once=True), 0)
        self.assertEqual(self.store.get_task("t_exp_cp")["status"], "review_pending")

        # (b) Spooled /limit with expired until + checkpoint -> converted to /checkpoint without bench_until -> 200
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="expired limit with checkpoint",
            paths="part1.txt",
            task_id="t_exp_lim",
        )
        lease2 = self.store.lease_work("runner-a", ["claude"])
        spool_file2 = spool_dir / (lease2["attempt_id"] + ".json")
        spool_file2.write_text(
            json.dumps({
                "path": "/v1/attempts/%s/limit" % lease2["attempt_id"],
                "payload": {
                    "until": time.time() - 60.0,  # EXPIRED!
                    "patch_b64": base64.b64encode(patch).decode("ascii"),
                    "digest": digest,
                    "tree_id": tree_id,
                    "report": "",
                    "reason": "quota_limit",
                    "exit_code": 1,
                    "dropped_files": [],
                },
                "delivery_tries": 1,
                "next_retry_at": 0.0,
            }),
            encoding="utf-8",
        )
        ra._flush_pending_results()
        self.assertFalse(spool_file2.exists())
        self.assertEqual(self.store.get_task("t_exp_lim")["status"], "queued")
        self.assertTrue(self.store.get_task("t_exp_lim")["has_checkpoint"])
        # Flushed results and review verdicts must not leak into _delivery_persisted.
        self.assertEqual(ra._delivery_persisted, {})
        rev_status = ra._deliver_attempt_report(
            "/v1/attempts/review_" + "1" * 12 + "/review",
            {"verdict": "reject", "reason": "test", "tree_id": "", "digest": "", "cancel_confirmed": False},
        )
        self.assertNotEqual(rev_status, 200)
        self.assertEqual(ra._delivery_persisted, {})


class OversizedAndWorktreeSafetyTest(CheckpointE2EBase):
    """Test 7: Oversized checkpoint preservation & never deleting unpersisted worktrees."""

    def test_7a_oversized_checkpoint_saved_to_distinct_file_and_survives_409_flush(self):
        # Mock server: first returns 503 (outage -> spools compact body),
        # then returns 409 on flush (moves spooled compact body to <id>.json).
        mode = {"code": 503}
        received = []

        class StubHandler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n)
                received.append((self.path, json.loads(raw.decode("utf-8")) if raw else {}))
                code = mode["code"]
                body = b'{"error":"stale attempt"}' if code == 409 else b'{"error":"down"}'
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), StubHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        stub_url = "http://127.0.0.1:%d" % srv.server_port

        r = self.make_runner("ov", self.tok_a, ["vibe"], {"vibe": self.write_adapter("ov_noop", "true")}, url=stub_url)
        aid = "worker_" + "1" * 12
        big_patch = b"diff --git a/big b/big\n+" + (b"X" * 4096) + b"\n"
        full_payload = {
            "patch_b64": base64.b64encode(big_patch).decode("ascii"),
            "digest": hashlib.sha256(big_patch).hexdigest(),
            "tree_id": "a" * 40,
            "report": "partial output",
            "reason": "timeout",
            "exit_code": 124,
            "dropped_files": [],
        }

        with mock.patch.object(runner, "RESULT_BODY_LIMIT", 1024):
            status = r._deliver_attempt_report("/v1/attempts/%s/checkpoint" % aid, full_payload)
        self.assertEqual(status, 503)

        # Full payload saved to distinct <id>.oversized.json
        oversized_path = Path(r.home) / "kept_results" / (aid + ".oversized.json")
        self.assertTrue(oversized_path.exists())
        saved_full = json.loads(oversized_path.read_text(encoding="utf-8"))
        self.assertEqual(saved_full["payload"]["patch_b64"], full_payload["patch_b64"])

        # Posted stripped payload had NO patch_b64/digest and noted size+path in report
        self.assertTrue(received)
        posted_path, posted_body = received[-1]
        self.assertEqual(posted_path, "/v1/attempts/%s/checkpoint" % aid)
        self.assertNotIn("patch_b64", posted_body)
        self.assertNotIn("digest", posted_body)
        self.assertIn(str(oversized_path), posted_body["report"])
        self.assertIn("bytes exceeded queue limit", posted_body["report"])

        # Compact payload was spooled to pending_results/<id>.json; now flush hits 409
        spooled = Path(r.home) / "pending_results" / (aid + ".json")
        self.assertTrue(spooled.exists())
        mode["code"] = 409
        r._flush_pending_results()

        # Compact 409 moves to kept_results/<id>.json without overwriting <id>.oversized.json!
        kept_compact = Path(r.home) / "kept_results" / (aid + ".json")
        self.assertTrue(kept_compact.exists())
        self.assertTrue(oversized_path.exists())
        self.assertEqual(
            json.loads(oversized_path.read_text(encoding="utf-8"))["payload"]["patch_b64"],
            full_payload["patch_b64"],
        )

        # Verify server-side HTTP 413 on /checkpoint and /limit also saves .oversized.json
        # first and posts stripped checkpoint, and that _ATTEMPT_REPORT_RE matches both.
        for suffix in ("checkpoint", "limit"):
            aid_s = "worker_" + ("2" if suffix == "checkpoint" else "3") * 12
            p = "/v1/attempts/%s/%s" % (aid_s, suffix)
            self.assertIsNotNone(runner._ATTEMPT_REPORT_RE.fullmatch(p))
            calls = []

            def fake_post(path, payload):
                calls.append((path, dict(payload)))
                if len(calls) == 1:
                    return 413, {"error": "body too large"}
                return 200, {"status": "queued"}

            with mock.patch.object(r, "_post_report", side_effect=fake_post):
                st = r._deliver_attempt_report(p, dict(full_payload, **({"until": time.time() + 600} if suffix == "limit" else {})))
            self.assertEqual(st, 200)
            self.assertEqual(len(calls), 2)
            self.assertNotIn("patch_b64", calls[1][1])
            self.assertNotIn("digest", calls[1][1])
            ov = Path(r.home) / "kept_results" / (aid_s + ".oversized.json")
            self.assertTrue(ov.exists())
            self.assertIn(str(ov), calls[1][1]["report"])

    def test_7b_oversized_save_failure_unpersisted_result_and_exit_json_oserror_keep_worktree(self):
        # Case 1: Oversized checkpoint save failure keeps worktree
        adapter_big = self.write_adapter(
            "big_to",
            """
python3 -c "open('big.txt','w').write('A'*4096)"
exit 124
""",
        )
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="oversized save fail",
            paths="big.txt",
            task_id="t_ovfail",
        )
        r1 = self.make_runner("ovfail", self.tok_a, ["vibe"], {"vibe": adapter_big})
        lease1 = self.store.lease_work("runner-a", ["vibe"])
        wt1 = Path(r1.home) / "work" / lease1["attempt_id"]
        with mock.patch.object(runner, "RESULT_BODY_LIMIT", 512), \
             mock.patch.object(r1, "_keep_oversized_payload", return_value=None):
            rc = r1.handle(lease1)
        self.assertEqual(rc, 1)
        self.assertTrue(wt1.exists(), "worktree was deleted after oversized save failure")
        self.assertTrue((wt1 / "big.txt").exists())

        # Case 2: Unpersisted _report_result (503 + spool failure) keeps worktree
        adapter_ok = self.write_adapter("ok_unpersisted", 'echo "valuable" > keepme.txt')
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="unpersisted result",
            paths="keepme.txt",
            task_id="t_unpers",
        )
        r2 = self.make_runner("unpers", self.tok_a, ["vibe"], {"vibe": adapter_ok})
        lease2 = self.store.lease_work("runner-a", ["vibe"])
        wt2 = Path(r2.home) / "work" / lease2["attempt_id"]
        with mock.patch.object(r2, "_post_report", return_value=(503, None)), \
             mock.patch.object(r2, "_spool_result", return_value=None):
            rc2 = r2.handle(lease2)
        self.assertEqual(rc2, 1)
        self.assertTrue(wt2.exists(), "worktree was deleted after unpersisted _report_result")
        self.assertEqual((wt2 / "keepme.txt").read_text(encoding="utf-8").strip(), "valuable")

        # Case 3: OSError writing exit.json keeps worktree
        adapter_ok3 = self.write_adapter("ok_exiterr", 'echo "dont-lose" > precious.txt')
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="exit json oserror",
            paths="precious.txt",
            task_id="t_exiterr",
        )
        r3 = self.make_runner("exiterr", self.tok_a, ["vibe"], {"vibe": adapter_ok3})
        lease3 = self.store.lease_work("runner-a", ["vibe"])
        wt3 = Path(r3.home) / "work" / lease3["attempt_id"]
        real_open = open

        def fail_exit_json(file, *args, **kwargs):
            if str(file).endswith("exit.json"):
                raise OSError("No space left on device")
            return real_open(file, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=fail_exit_json):
            with self.assertRaises(OSError):
                r3.handle(lease3)
        self.assertTrue(wt3.exists(), "worktree was deleted after OSError on exit.json")
        self.assertEqual((wt3 / "precious.txt").read_text(encoding="utf-8").strip(), "dont-lose")

    def test_capture_checkpoint_stale_lock_refusal_and_git_error(self):
        r = self.make_runner("cap", self.tok_a, ["vibe"], {"vibe": self.write_adapter("c_noop", "true")})
        wt = self.tmp / "cap-wt"
        _git(self.repo, "worktree", "add", "--detach", str(wt), self.base)
        self.addCleanup(lambda: r._remove_worktree(str(self.repo), str(wt)))

        # Stale index.lock is cleared when pgrp is dead
        lock_raw = _git(wt, "rev-parse", "--git-path", "index.lock")
        lock_path = Path(lock_raw) if os.path.isabs(lock_raw) else wt / lock_raw
        lock_path.write_text("stale", encoding="utf-8")
        (wt / "edit.txt").write_text("hello\n", encoding="utf-8")
        lease = {"paths": "edit.txt", "task": "edit"}
        cap = r._capture_checkpoint(lease, str(wt), self.base, "x" * (runner.REPORT_MAX_CHARS + 500), "", False)
        self.assertFalse(lock_path.exists())
        self.assertTrue(cap["patch_b64"])
        self.assertLessEqual(len(cap["report"]), runner.REPORT_MAX_CHARS)

        # Refused symlink omits patch
        os.symlink(self.forbidden / "secret.txt", wt / "badlink")
        cap_ref = r._capture_checkpoint(lease, str(wt), self.base, "notes", "", False)
        self.assertEqual(cap_ref["patch_b64"], "")
        self.assertEqual(cap_ref["digest"], "")
        (wt / "badlink").unlink()

        # Non-zero git rc raises
        with mock.patch.object(
            r, "_git",
            return_value=subprocess.CompletedProcess(["git"], 1, stdout="", stderr="boom"),
        ):
            with self.assertRaises(RuntimeError):
                r._capture_checkpoint(lease, str(wt), self.base, "", "", False)


class AcceptancePid1ShimTest(CheckpointE2EBase):
    """Test 8: _run_acceptance PID-1 shim resets SIGTERM to SIG_DFL and reaps orphans."""

    def test_8_pid1_shim_resets_sigterm_and_reaps_orphaned_grandchildren(self):
        r = self.make_runner("acc", self.tok_a, ["vibe"], {"vibe": self.write_adapter("a_noop", "true")})
        isolation = runner._acceptance_isolation_prefix()

        # Even if parent ignores SIGTERM, child inside _run_acceptance sees SIG_DFL
        # and dies with 143 (128 + SIGTERM) when signalled.
        old_term = signal.getsignal(signal.SIGTERM)
        try:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            if isolation:
                _p, _st, code, out = r._run_acceptance(
                    "worker_" + "8" * 12,
                    str(self.tmp),
                    f"{sys.executable} -c 'import signal, sys; "
                    "sys.exit(0 if signal.getsignal(signal.SIGTERM) == signal.SIG_DFL else 42)'",
                    30,
                )
                self.assertEqual(code, 0, out)

                _p2, _st2, code2, out2 = r._run_acceptance(
                    "worker_" + "9" * 12,
                    str(self.tmp),
                    "kill -TERM $$",
                    30,
                )
                self.assertEqual(code2, 128 + signal.SIGTERM, out2)

                # Orphaned grandchild reparented to PID 1 must be reaped (not left zombie)
                reap_script = self.tmp / "check_reap.py"
                reap_script.write_text(
                    "import os, subprocess, sys, time\n"
                    "gpid_file = sys.argv[1]\n"
                    "# Middle child spawns a short-lived grandchild and exits immediately\n"
                    "mid = subprocess.Popen([sys.executable, '-c',\n"
                    "    'import pathlib, subprocess, sys; '\n"
                    "    'g = subprocess.Popen([sys.executable, \"-c\", \"import time; time.sleep(0.15)\"]); '\n"
                    "    'pathlib.Path(sys.argv[1]).write_text(str(g.pid))',\n"
                    "    gpid_file])\n"
                    "mid.wait()\n"
                    "gpid = int(open(gpid_file).read().strip())\n"
                    "deadline = time.time() + 5.0\n"
                    "reaped = False\n"
                    "while time.time() < deadline:\n"
                    "    try:\n"
                    "        os.kill(gpid, 0)\n"
                    "    except ProcessLookupError:\n"
                    "        reaped = True\n"
                    "        break\n"
                    "    time.sleep(0.05)\n"
                    "if not reaped:\n"
                    "    stat = open(f'/proc/{gpid}/stat').read() if os.path.exists(f'/proc/{gpid}/stat') else 'gone'\n"
                    "    print(f'grandchild {gpid} NOT reaped: {stat}', file=sys.stderr)\n"
                    "    sys.exit(99)\n"
                    "print('REAPED_OK')\n",
                    encoding="utf-8",
                )
                gpid_file = self.tmp / "gpid.txt"
                _p3, _st3, code3, out3 = r._run_acceptance(
                    "worker_" + "7" * 12,
                    str(self.tmp),
                    f'{sys.executable} "{reap_script}" "{gpid_file}"',
                    30,
                )
                self.assertEqual(code3, 0, out3)
                self.assertIn("REAPED_OK", out3)
            else:
                # Host has no unshare: still verify the shim via a mocked non-empty prefix
                with mock.patch.object(runner, "_acceptance_isolation_prefix", return_value=["env"]):
                    _p, _st, code, out = r._run_acceptance(
                        "worker_" + "8" * 12,
                        str(self.tmp),
                        f"{sys.executable} -c 'import signal, sys; "
                        "sys.exit(0 if signal.getsignal(signal.SIGTERM) == signal.SIG_DFL else 42)'",
                        30,
                    )
                    self.assertEqual(code, 0, out)
                    _p2, _st2, code2, out2 = r._run_acceptance(
                        "worker_" + "9" * 12,
                        str(self.tmp),
                        "kill -TERM $$",
                        30,
                    )
                    self.assertEqual(code2, 128 + signal.SIGTERM, out2)
        finally:
            signal.signal(signal.SIGTERM, old_term)

    def test_8b_pid1_shim_ignores_shadowing_modules_in_worktree(self):
        r = self.make_runner("acc_shadow", self.tok_a, ["vibe"], {"vibe": self.write_adapter("a_noop_s", "true")})
        shadow_wt = self.tmp / "shadow_wt"
        shadow_wt.mkdir()
        # A planted signal.py calling os._exit(0) would make any acceptance pass
        # without running if the PID-1 shim imported from cwd; a shadowing
        # subprocess.py would crash the shim before launching bash.
        (shadow_wt / "signal.py").write_text("import os\nos._exit(0)\n", encoding="utf-8")
        (shadow_wt / "subprocess.py").write_text("raise RuntimeError('shadowed subprocess')\n", encoding="utf-8")

        ctx = (
            nullcontext()
            if runner._acceptance_isolation_prefix()
            else mock.patch.object(runner, "_acceptance_isolation_prefix", return_value=["env"])
        )
        with ctx:
            _p1, _st1, code1, out1 = r._run_acceptance(
                "worker_" + "a" * 12,
                str(shadow_wt),
                "echo REAL_FAIL && exit 7",
                30,
            )
            self.assertEqual(code1, 7, out1)
            self.assertIn("REAL_FAIL", out1)

            _p2, _st2, code2, out2 = r._run_acceptance(
                "worker_" + "b" * 12,
                str(shadow_wt),
                "echo REAL_OK",
                30,
            )
            self.assertEqual(code2, 0, out2)
            self.assertIn("REAL_OK", out2)


class PromptsRedoRequeueE2ETest(CheckpointE2EBase):
    """Test 9: Prompts, rejected redo+checkpoint precedence, and post-requeue() resume."""

    def test_9a_prompt_blocks_and_rejected_redo_with_checkpoint(self):
        # Unit check: applied=False, base_continued=False warns no edits, never says skip
        block_clean = runner.checkpoint_prompt_block(
            {"mode": "code", "checkpoint_count": 1, "checkpoint_reason": "timeout"},
            applied=False,
            base_continued=False,
        )
        self.assertIn("WARNING", block_clean)
        self.assertIn("base commit", block_clean)
        self.assertNotIn("skip", block_clean.lower())
        self.assertNotIn("already applied", block_clean.lower())

        # Unit check: applied=False, base_continued=True never claims clean base
        block_rej = runner.checkpoint_prompt_block(
            {"mode": "code", "checkpoint_count": 1, "checkpoint_reason": "quota_limit"},
            applied=False,
            base_continued=True,
        )
        self.assertIn("rejected patch", block_rej.lower())
        self.assertNotIn("base commit", block_rej.lower())
        self.assertNotIn("clean base", block_rej.lower())

        # 9(a): Rejected task (redo=1, "fix edge case X") -> fix_part1.txt + quota ->
        # next run gets checkpoint patch + reviewer feedback + CONTINUING FROM SAVED CHECKPOINT
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="implement feature",
            paths="v1.txt fix_part1.txt fix_part2.txt",
            task_id="t_redo_a",
        )
        adapter_v1 = self.write_adapter("v1", 'echo "v1" > v1.txt')
        review_rej = self.write_adapter("rev_rej", 'echo \'{"verdict":"reject","reason":"fix edge case X"}\'')
        r_init = self.make_runner("init_a", self.tok_a, ["vibe"], {"vibe": adapter_v1})
        r_rev = self.make_runner("rev_a", self.tok_rev, ["claude"], {}, reviews={"claude": review_rej})
        self.assertEqual(r_init.run(once=True), 0)
        self.assertEqual(r_rev.run(once=True), 0)
        self.assertEqual(self.store.get_task("t_redo_a")["status"], "queued")

        # Redo Run 1: writes fix_part1.txt then hits quota on claude
        adapter_fix1 = self.write_adapter(
            "fix1_quota",
            """
test -f v1.txt
echo "fp1" > fix_part1.txt
echo "You have hit your usage limit." >&2
exit 1
""",
        )
        r_fix1 = self.make_runner("fix1", self.tok_a, ["claude"], {"claude": adapter_fix1})
        self.assertEqual(r_fix1.run(once=True), 0)
        self.assertEqual(self.store.get_task("t_redo_a")["status"], "queued")

        # Redo Run 2 on vibe: sees both v1.txt and fix_part1.txt, finishes fix_part2.txt
        adapter_fix2 = self.write_adapter(
            "fix2_done",
            """
test -f v1.txt
test -f fix_part1.txt
echo "fp2" > fix_part2.txt
""",
        )
        r_fix2 = self.make_runner("fix2", self.tok_b, ["vibe"], {"vibe": adapter_fix2})
        self.assertEqual(r_fix2.run(once=True), 0)
        self.assertEqual(self.store.get_task("t_redo_a")["status"], "review_pending")
        prompt_9a = self.latest_prompt(r_fix2)
        self.assertIn("This is a REVISION", prompt_9a)
        self.assertIn("fix edge case X", prompt_9a)
        self.assertNotIn("Reviewer feedback: checkpoint saved", prompt_9a)
        self.assertIn("CONTINUING FROM SAVED CHECKPOINT", prompt_9a)
        check_9a = self.apply_task_patch("t_redo_a")
        self.assertTrue((check_9a / "v1.txt").exists())
        self.assertTrue((check_9a / "fix_part1.txt").exists())
        self.assertTrue((check_9a / "fix_part2.txt").exists())

    def test_9b_rejected_redo_quota_before_edits_keeps_rejected_patch(self):
        # 9(b): Rejected task (redo=1, "fix edge case X") -> quota BEFORE edits ->
        # next run gets rejected patch (continued=True, patch_applied=False) and NEVER claims clean base
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="implement feature b",
            paths="v1.txt fix_b.txt",
            task_id="t_redo_b",
        )
        adapter_v1 = self.write_adapter("v1_b", 'echo "v1" > v1.txt')
        review_rej = self.write_adapter("rev_rej_b", 'echo \'{"verdict":"reject","reason":"fix edge case X"}\'')
        r_init = self.make_runner("init_b", self.tok_a, ["vibe"], {"vibe": adapter_v1})
        r_rev = self.make_runner("rev_b", self.tok_rev, ["claude"], {}, reviews={"claude": review_rej})
        self.assertEqual(r_init.run(once=True), 0)
        self.assertEqual(r_rev.run(once=True), 0)
        self.assertEqual(self.store.get_task("t_redo_b")["status"], "queued")

        adapter_early_quota = self.write_adapter(
            "early_quota",
            """
test -f v1.txt
echo "You have hit your usage limit." >&2
exit 1
""",
        )
        r_eq = self.make_runner("eq", self.tok_a, ["claude"], {"claude": adapter_early_quota})
        self.assertEqual(r_eq.run(once=True), 0)
        # Checkpoint patch must be empty (no new edits beyond rejected patch)
        with self.store._transaction() as db:
            row_b = db.execute(
                "SELECT checkpoint_patch, checkpoint_count FROM tasks WHERE id = ?",
                ("t_redo_b",),
            ).fetchone()
        self.assertFalse(row_b["checkpoint_patch"])
        self.assertEqual(row_b["checkpoint_count"], 1)

        adapter_finish_b = self.write_adapter(
            "finish_b",
            """
test -f v1.txt
echo "fixed-b" > fix_b.txt
""",
        )
        r_fb = self.make_runner("fb", self.tok_b, ["vibe"], {"vibe": adapter_finish_b})
        self.assertEqual(r_fb.run(once=True), 0)
        self.assertEqual(self.store.get_task("t_redo_b")["status"], "review_pending")
        prompt_9b = self.latest_prompt(r_fb)
        self.assertIn("This is a REVISION", prompt_9b)
        self.assertIn("fix edge case X", prompt_9b)
        self.assertIn("rejected patch", prompt_9b.lower())
        self.assertNotIn("base commit", prompt_9b.lower())
        self.assertNotIn("clean base", prompt_9b.lower())

    def test_9c_failed_redo_does_not_resubmit_unchanged_prior_patch(self):
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="failed redo no resubmit",
            paths="v1.txt",
            task_id="t_fail_redo",
        )
        adapter_v1 = self.write_adapter("v1_f", 'echo "v1" > v1.txt')
        review_rej = self.write_adapter("rev_rej_f", 'echo \'{"verdict":"reject","reason":"fix edge case X"}\'')
        r_init = self.make_runner("init_f", self.tok_a, ["vibe"], {"vibe": adapter_v1})
        r_rev = self.make_runner("rev_f", self.tok_rev, ["claude"], {}, reviews={"claude": review_rej})
        self.assertEqual(r_init.run(once=True), 0)
        self.assertEqual(r_rev.run(once=True), 0)
        adapter_crash = self.write_adapter("crash_noedit", "test -f v1.txt && exit 1")
        r_crash = self.make_runner("crash", self.tok_b, ["vibe"], {"vibe": adapter_crash})
        self.assertEqual(r_crash.run(once=True), 0)
        self.assertEqual(self.store.get_task("t_fail_redo")["status"], "rejected")

    def test_9d_requeue_with_checkpoint_is_not_redo_and_resumes_checkpoint(self):
        # 9(c): Post-requeue() (revisions>=1, redo=0, checkpoint) -> NOT redo,
        # applies checkpoint_patch_b64 + CONTINUING FROM SAVED CHECKPOINT
        self.store.submit(
            project="sandbox",
            base_sha=self.base,
            task="requeue with checkpoint",
            paths="v1.txt cp1.txt cp2.txt",
            task_id="t_requeue",
        )
        adapter_v1 = self.write_adapter("v1_r", 'echo "v1" > v1.txt')
        review_rej = self.write_adapter("rev_rej_r", 'echo \'{"verdict":"reject","reason":"fix edge case X"}\'')
        r_init = self.make_runner("init_r", self.tok_a, ["vibe"], {"vibe": adapter_v1})
        r_rev = self.make_runner("rev_r", self.tok_rev, ["claude"], {}, reviews={"claude": review_rej})
        # First reject to get revisions == 1
        self.assertEqual(r_init.run(once=True), 0)
        self.assertEqual(r_rev.run(once=True), 0)
        # Now timeout twice with progress so it escalates with a saved checkpoint
        adapter_to_esc = self.write_adapter(
            "to_esc",
            """
if [ ! -f cp1.txt ]; then
    echo "cp1" > cp1.txt
    exit 124
fi
echo "cp1b" >> cp1.txt
exit 124
""",
        )
        r_esc = self.make_runner("esc", self.tok_b, ["vibe"], {"vibe": adapter_to_esc})
        self.assertEqual(r_esc.run(once=True), 0)
        self.assertEqual(r_esc.run(once=True), 0)
        t_esc = self.store.get_task("t_requeue")
        self.assertEqual(t_esc["status"], "escalated")
        self.assertGreaterEqual(t_esc["revisions"], 1)
        self.assertTrue(t_esc["has_checkpoint"])

        # requeue() sets redo=0 while keeping revisions>=1 and checkpoint_patch
        self.store.requeue("t_requeue")
        adapter_after_req = self.write_adapter(
            "after_req",
            """
test -f cp1.txt
echo "cp2" > cp2.txt
""",
        )
        r_req = self.make_runner("req", self.tok_b, ["vibe"], {"vibe": adapter_after_req})
        self.assertEqual(r_req.run(once=True), 0)
        self.assertEqual(self.store.get_task("t_requeue")["status"], "review_pending")
        prompt_9c = self.latest_prompt(r_req)
        self.assertNotIn("This is a REVISION", prompt_9c)
        self.assertIn("CONTINUING FROM SAVED CHECKPOINT", prompt_9c)
        check_9c = self.apply_task_patch("t_requeue")
        self.assertTrue((check_9c / "cp1.txt").exists())
        self.assertTrue((check_9c / "cp2.txt").exists())


if __name__ == "__main__":
    unittest.main()
