"""Tests for runner.acceptance_excerpt and no-test prompt lines."""
import base64
import calendar
import hashlib
import json
import os
import subprocess
import tempfile
import threading
import time
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import runner

ROOT = Path(__file__).resolve().parent
WORKER_TEST_LINE = (
    "The runner runs the acceptance check after you. Run a test yourself only "
    "when the task tells you to, and then only that one."
)
NO_TEST_LINE = (
    "The runner runs acceptance tests itself and gives you the result, "
    "do not try to run tests."
)
VIBE_EXISTING_DONT_RUN = (
    "Do not run the tests, the acceptance command or any other test command "
    "yourself: test commands are denied here. Judge the change by reading it."
)
EQ_SEP = "=" * 70
DASH_SEP = "-" * 70


def _git(cwd, *args, text=True):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({
        "GIT_AUTHOR_NAME": "tester",
        "GIT_AUTHOR_EMAIL": "tester@example.invalid",
        "GIT_COMMITTER_NAME": "tester",
        "GIT_COMMITTER_EMAIL": "tester@example.invalid",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    })
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        check=True,
        capture_output=True,
        text=text,
    )
    return proc.stdout.strip() if text else proc.stdout


class _RecordingQueue:
    """Minimal local HTTP queue server on 127.0.0.1:0 that records POST payloads."""

    def __init__(self):
        self.requests = []
        queue = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                body = json.loads(raw.decode("utf-8")) if raw else None
                queue.requests.append((self.path, body))
                data = b'{"ok": true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.httpd.server_port
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


def _unittest_block(flavour, test_name, exc_line, body_extra=""):
    lines = [
        EQ_SEP,
        "%s: %s (test_sample.SampleTest.%s)" % (flavour, test_name, test_name),
        DASH_SEP,
        "Traceback (most recent call last):",
        '  File "test_sample.py", line 12, in %s' % test_name,
        "    self.check()",
    ]
    if body_extra:
        lines.append(body_extra)
    lines.append(exc_line)
    lines.append("")
    return "\n".join(lines) + "\n"


def _resource_warning_noise(min_bytes=42000):
    chunk = (
        "/usr/lib/python3.12/unittest/case.py:589: ResourceWarning: "
        "unclosed <socket.socket fd=7, family=2, type=1, proto=0>\n"
        "ResourceWarning: Enable tracemalloc to get the object allocation traceback\n"
    )
    repeats = (min_bytes // len(chunk)) + 1
    return chunk * repeats


def next_nine_thirty_one_utc():
    """Epoch of the next 9:31 PM UTC.

    The reset lines in these tests name their zone ("(UTC)"), so the expected
    time is computed in UTC as well (time.gmtime + calendar.timegm): the host's
    own zone must play no part, or an Asia/Kolkata host is 19800 s off.
    """
    now = time.time()
    today = time.gmtime(now)
    target = calendar.timegm((today.tm_year, today.tm_mon, today.tm_mday, 21, 31, 0))
    return target if target > now else target + 86400


class RunnerReasonsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="runner-reasons-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(os.path.realpath(self._tmp.name))

        self._orig_excl = os.environ.get("FLEET_EXCLUSIONS")
        self.excl = self.tmp / "exclusions.json"
        self.excl.write_text(
            json.dumps({"paths": [], "processes": []}), encoding="utf-8"
        )
        os.environ["FLEET_EXCLUSIONS"] = str(self.excl)
        self.addCleanup(self._restore_env)

        self.home = self.tmp / "runner-home"
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-q")
        (self.repo / "README.md").write_text("seed\n", encoding="utf-8")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-qm", "init")
        self.base_sha = _git(self.repo, "rev-parse", "HEAD")

        self.worker_adapter = self.tmp / "worker.sh"
        self.worker_adapter.write_text(
            "#!/usr/bin/env bash\nset -u\ncd \"$1\"\necho worker-edit >> README.md\n",
            encoding="utf-8",
        )
        self.worker_adapter.chmod(0o755)

        self.review_adapter = self.tmp / "review.sh"
        self.review_adapter.write_text(
            "#!/usr/bin/env bash\nset -u\necho '{\"verdict\":\"pass\",\"reason\":\"ok\"}'\n",
            encoding="utf-8",
        )
        self.review_adapter.chmod(0o755)

        self.queue = _RecordingQueue()
        self.addCleanup(self.queue.close)
        self._patch_seq = 0

    def _restore_env(self):
        if self._orig_excl is None:
            os.environ.pop("FLEET_EXCLUSIONS", None)
        else:
            os.environ["FLEET_EXCLUSIONS"] = self._orig_excl

    def _make_runner(self):
        args = types.SimpleNamespace(
            queue=self.queue.url,
            token="unit-test-runner-auth",
            providers=["codex", "vibe"],
            adapters={
                "codex": str(self.worker_adapter),
                "vibe": str(self.worker_adapter),
            },
            reviews={
                "codex": str(self.review_adapter),
                "vibe": str(self.review_adapter),
            },
            projects={"sandbox": str(self.repo)},
            home=str(self.home),
            heartbeat=30.0,
            idle=1.0,
            clone_dir=str(self.tmp / "clones"),
        )
        return runner.Runner(args, clock=lambda: 1000.0, sleep=lambda _s: None)

    def _make_patch(self):
        self._patch_seq += 1
        scratch = self.tmp / ("patch-src-%d" % self._patch_seq)
        _git(self.tmp, "clone", "-q", str(self.repo), str(scratch))
        (scratch / "README.md").write_text("seed\ncandidate\n", encoding="utf-8")
        _git(scratch, "add", "-A")
        patch = _git(
            scratch,
            "diff",
            "--cached",
            "--binary",
            "--no-renames",
            self.base_sha,
            text=False,
        )
        tree_id = _git(scratch, "write-tree")
        return (
            base64.b64encode(patch).decode("ascii"),
            hashlib.sha256(patch).hexdigest(),
            tree_id,
        )

    def _review_lease(self, attempt_id, acceptance, work_limit=42):
        patch_b64, digest, tree_id = self._make_patch()
        return {
            "attempt_id": attempt_id,
            "task_id": "t1",
            "kind": "review",
            "provider": "vibe",
            "project": "sandbox",
            "base_sha": self.base_sha,
            "task": "Update README",
            "paths": "README.md",
            "acceptance": acceptance,
            "work_limit": work_limit,
            "revisions": 0,
            "last_feedback": None,
            "lease_expires": time.time() + 60,
            "patch_b64": patch_b64,
            "digest": digest,
            "tree_id": tree_id,
        }

    def test_1_acceptance_excerpt_blocks_and_oversized_first_block(self):
        # Realistic unittest output with 70-dash divider right after FAIL/ERROR,
        # docstring-bearing failure, block without internal divider, and missing
        # separator before Ran (no duplication of Ran/FAILED).
        with_doc = (
            EQ_SEP + "\n"
            "FAIL: test_doc (test_sample.SampleTest.test_doc)\n"
            "Checks documented failure.\n"
            + DASH_SEP + "\n"
            "Traceback (most recent call last):\n"
            '  File "test_sample.py", line 5, in test_doc\n'
            "    self.assertTrue(False)\n"
            "AssertionError: False is not true\n\n"
            + EQ_SEP + "\n"
            "ERROR: test_terse (test_sample.SampleTest.test_terse)\n"
            "ModuleNotFoundError: No module named 'missing_mod'\n"
            + DASH_SEP + "\n"
            "Ran 2 tests in 0.005s\n\n"
            "FAILED (failures=1, errors=1)\n"
        )
        excerpt = runner.acceptance_excerpt(with_doc)
        self.assertIn("FAIL: test_doc", excerpt)
        self.assertIn("Traceback (most recent call last):", excerpt)
        self.assertIn("AssertionError: False is not true", excerpt)
        self.assertIn("ERROR: test_terse", excerpt)
        self.assertIn("ModuleNotFoundError: No module named 'missing_mod'", excerpt)
        self.assertEqual(excerpt.count("Ran 2 tests in 0.005s"), 1)
        self.assertEqual(excerpt.count("FAILED (failures=1, errors=1)"), 1)

        # Even if separator before Ran is omitted, Ran/FAILED are not duplicated.
        no_sep_before_ran = (
            _unittest_block("FAIL", "test_one", "AssertionError: 1 != 2").rstrip("\n")
            + "\nRan 1 test in 0.002s\n\nFAILED (failures=1)\n"
        )
        excerpt_no_sep = runner.acceptance_excerpt(no_sep_before_ran)
        self.assertIn("FAIL: test_one", excerpt_no_sep)
        self.assertIn("Traceback (most recent call last):", excerpt_no_sep)
        self.assertIn("AssertionError: 1 != 2", excerpt_no_sep)
        self.assertEqual(excerpt_no_sep.count("Ran 1 test in 0.002s"), 1)
        self.assertEqual(excerpt_no_sep.count("FAILED (failures=1)"), 1)

        # Single block exceeding limit must keep failure text instead of only
        # '... (1 more failure blocks)'.
        huge_single = (
            _unittest_block(
                "FAIL",
                "test_huge",
                "AssertionError: final-marker-expected",
                body_extra="    " + ("x" * 2400),
            )
            + DASH_SEP + "\n"
            "Ran 1 test in 0.010s\n\n"
            "FAILED (failures=1)\n"
        )
        single_out = runner.acceptance_excerpt(huge_single, limit=1500)
        self.assertLessEqual(len(single_out), 1500)
        self.assertIn("FAIL: test_huge", single_out)
        self.assertIn("AssertionError: final-marker-expected", single_out)
        self.assertNotIn("more failure blocks", single_out)

        # Multiple blocks where the first block alone exceeds limit still keeps
        # failure text and reports the remaining blocks.
        huge_multi = (
            huge_single.split(DASH_SEP + "\nRan ")[0]
            + _unittest_block("ERROR", "test_second", "RuntimeError: second")
            + _unittest_block("FAIL", "test_third", "AssertionError: third")
            + DASH_SEP + "\n"
            "Ran 3 tests in 0.020s\n\n"
            "FAILED (failures=2, errors=1)\n"
        )
        multi_out = runner.acceptance_excerpt(huge_multi, limit=1500)
        self.assertLessEqual(len(multi_out), 1500 + 60)
        self.assertIn("FAIL: test_huge", multi_out)
        self.assertIn("AssertionError: final-marker-expected", multi_out)
        self.assertTrue(multi_out.endswith("... (2 more failure blocks)"), multi_out)

    def test_2_review_flow_uses_acceptance_excerpt_and_redacts(self):
        r = self._make_runner()
        fake_secret = "gh" + "p_" + "K8" * 18

        # 1. Failing acceptance: reject reason uses acceptance_excerpt + redaction.
        fail_output = (
            ".FE\n"
            + _unittest_block(
                "FAIL",
                "test_alpha",
                "AssertionError: leaked " + fake_secret,
            )
            + _unittest_block(
                "ERROR",
                "test_beta",
                "RuntimeError: beta blew up",
            )
            + DASH_SEP + "\n"
            "Ran 3 tests in 0.015s\n\n"
            "FAILED (failures=1, errors=1)\n"
            + _resource_warning_noise()
        )
        fail_file = self.tmp / "fail_out.txt"
        fail_file.write_text(fail_output, encoding="utf-8")

        aid_fail = "review_" + "1" * 12
        lease_fail = self._review_lease(
            aid_fail, acceptance='grep -q candidate README.md || exit 0; '
                                 'cat "%s"; exit 2' % fail_file
        )
        self.assertEqual(r.handle(lease_fail), 0)

        posted = [body for path, body in self.queue.requests if path == "/v1/attempts/%s/review" % aid_fail]
        self.assertEqual(len(posted), 1)
        self.assertEqual(posted[0]["verdict"], "reject")
        reason = posted[0]["reason"]
        self.assertTrue(reason.startswith("acceptance failed (exit 2): "), reason[:60])
        self.assertIn("FAIL: test_alpha", reason)
        self.assertIn("Traceback (most recent call last):", reason)
        self.assertIn("AssertionError: leaked [REDACTED:github-token]", reason)
        self.assertIn("ERROR: test_beta", reason)
        self.assertIn("RuntimeError: beta blew up", reason)
        self.assertEqual(reason.count("Ran 3 tests in 0.015s"), 1)
        self.assertEqual(reason.count("FAILED (failures=1, errors=1)"), 1)
        self.assertNotIn("ResourceWarning", reason)
        self.assertNotIn("Enable tracemalloc", reason)
        self.assertFalse(fake_secret in reason, "raw secret leaked in reject reason")

        # 2. Passing acceptance: acceptance_result["output_tail"] uses
        # acceptance_excerpt and preserves redaction.
        pass_output = (
            _unittest_block("FAIL", "test_logged", "AssertionError: leaked " + fake_secret)
            + DASH_SEP + "\n"
            "Ran 1 test in 0.001s\n\n"
            "OK\n"
            + _resource_warning_noise()
        )
        pass_file = self.tmp / "pass_out.txt"
        pass_file.write_text(pass_output, encoding="utf-8")

        aid_pass = "review_" + "2" * 12
        lease_pass = self._review_lease(aid_pass, acceptance='cat "%s"' % pass_file)
        self.assertEqual(r.handle(lease_pass), 0)

        spec = json.loads(
            (self.home / "attempts" / aid_pass / "review_input.json").read_text(
                encoding="utf-8"
            )
        )
        tail = spec["acceptance_result"]["output_tail"]
        self.assertEqual(spec["acceptance_result"]["code"], 0)
        self.assertIn("FAIL: test_logged", tail)
        self.assertIn("Traceback (most recent call last):", tail)
        self.assertIn("AssertionError: leaked [REDACTED:github-token]", tail)
        self.assertIn("Ran 1 test in 0.001s", tail)
        self.assertIn("OK", tail)
        self.assertNotIn("ResourceWarning", tail)
        self.assertFalse(fake_secret in tail, "raw secret leaked in output_tail")

        # 3. Timeout text stays unchanged (no real sleep: stub _run_acceptance).
        aid_to = "review_" + "3" * 12
        lease_to = self._review_lease(aid_to, acceptance="true", work_limit=37)

        def fake_timeout(*_args, **_kwargs):
            state = runner._LeaseState()
            state.timed_out = True
            return None, state, 124, "partial output"

        r._run_acceptance = fake_timeout
        self.assertEqual(r.handle(lease_to), 0)
        posted_to = [body for path, body in self.queue.requests if path == "/v1/attempts/%s/review" % aid_to]
        self.assertEqual(len(posted_to), 1)
        self.assertEqual(posted_to[0]["verdict"], "reject")
        self.assertEqual(posted_to[0]["reason"], "acceptance timed out after 37s")

    def test_3_acceptance_excerpt_resource_warning_30_blocks_and_non_unittest(self):
        # 1. Realistic unittest output with 40 KB of ResourceWarning lines
        # following two FAIL/ERROR blocks.
        noise = _resource_warning_noise(42000)
        self.assertGreater(len(noise), 40000)
        realistic = (
            "..FE\n"
            + _unittest_block("FAIL", "test_alpha", "AssertionError: 1 != 2")
            + _unittest_block("ERROR", "test_beta", "RuntimeError: boom")
            + DASH_SEP + "\n"
            "Ran 4 tests in 0.023s\n\n"
            "FAILED (failures=1, errors=1)\n"
            + noise
        )
        excerpt = runner.acceptance_excerpt(realistic)
        self.assertIn("FAIL: test_alpha", excerpt)
        self.assertIn("Traceback (most recent call last):", excerpt)
        self.assertIn("AssertionError: 1 != 2", excerpt)
        self.assertIn("ERROR: test_beta", excerpt)
        self.assertIn("RuntimeError: boom", excerpt)
        self.assertLess(excerpt.index("FAIL: test_alpha"), excerpt.index("ERROR: test_beta"))
        self.assertEqual(excerpt.count("Ran 4 tests in 0.023s"), 1)
        self.assertEqual(excerpt.count("FAILED (failures=1, errors=1)"), 1)
        self.assertNotIn("ResourceWarning", excerpt)
        self.assertNotIn("Enable tracemalloc", excerpt)

        # 2. 30-block realistic unittest output cut at whole blocks.
        blocks = [
            _unittest_block(
                "FAIL",
                "test_case_%02d" % idx,
                "AssertionError: expected %02d != -1" % idx,
            )
            for idx in range(30)
        ]
        many = (
            "".join(blocks)
            + DASH_SEP + "\n"
            "Ran 30 tests in 0.500s\n\n"
            "FAILED (failures=30)\n"
        )
        limit = 1500
        many_excerpt = runner.acceptance_excerpt(many, limit=limit)
        self.assertLessEqual(len(many_excerpt), limit + 60)
        self.assertIn("more failure blocks)", many_excerpt)

        kept_indices = [
            idx for idx in range(30) if ("FAIL: test_case_%02d" % idx) in many_excerpt
        ]
        self.assertGreater(len(kept_indices), 0)
        self.assertEqual(kept_indices, list(range(len(kept_indices))))
        for idx in kept_indices:
            self.assertIn("AssertionError: expected %02d != -1" % idx, many_excerpt)
        first_dropped = len(kept_indices)
        self.assertLess(first_dropped, 30)
        self.assertNotIn("test_case_%02d" % first_dropped, many_excerpt)
        self.assertNotIn("expected %02d != -1" % first_dropped, many_excerpt)
        self.assertTrue(
            many_excerpt.endswith("... (%d more failure blocks)" % (30 - first_dropped)),
            many_excerpt[-80:],
        )

        # 3. Non-unittest output returns the last 1500 chars.
        cargo_out = ("compiling crate line\n" * 150) + "error[E0308]: mismatched types\n"
        self.assertGreater(len(cargo_out), 2000)
        self.assertEqual(runner.acceptance_excerpt(cargo_out), cargo_out[-1500:])

    def test_4_worker_prompt_has_no_test_line_after_acceptance(self):
        r = self._make_runner()
        attempt_id = "worker_" + "a" * 12
        lease = {
            "attempt_id": attempt_id,
            "task_id": "t4",
            "kind": "worker",
            "provider": "codex",
            "project": "sandbox",
            "base_sha": self.base_sha,
            "task": "Update README",
            "paths": "README.md",
            "acceptance": "python3 -m unittest discover",
            "work_limit": 60,
            "revisions": 0,
            "last_feedback": None,
            "lease_expires": time.time() + 60,
        }
        self.assertEqual(r.handle(lease), 0)
        prompt = (self.home / "attempts" / attempt_id / "prompt.txt").read_text(
            encoding="utf-8"
        )
        lines = prompt.splitlines()
        acc_idx = lines.index("Acceptance: python3 -m unittest discover")
        self.assertEqual(lines[acc_idx + 1], WORKER_TEST_LINE)
        self.assertEqual(lines.count(WORKER_TEST_LINE), 1)
        self.assertEqual(prompt.count(WORKER_TEST_LINE), 1)
        # a brief that asks for a test run is not contradicted
        self.assertNotIn("do not try to run", prompt)

    def _shared_review_prompt(self):
        """The prompt a review adapter hands its reviewer, as built by the one
        shared workers/_review_prompt.sh (source it, call review_prompt)."""
        with tempfile.TemporaryDirectory() as tmp:
            spec = Path(tmp) / "review_input.json"
            spec.write_text(json.dumps({"task": "Read it", "acceptance": "",
                                        "paths": "", "base": "abc123"}),
                            encoding="utf-8")
            proc = subprocess.run(
                ["bash", "-c", 'source "$1"; review_prompt "$2"', "review_prompt",
                 str(ROOT / "workers" / "_review_prompt.sh"), str(spec)],
                capture_output=True, text=True, timeout=120,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def test_5_review_scripts_have_no_test_line_and_preserve_vibe_sentence(self):
        """The reviewer's words live once, in workers/_review_prompt.sh: the
        prompt it builds carries both sentences exactly once, and every review
        adapter sources it instead of keeping a copy that can drift."""
        prompt = self._shared_review_prompt()
        self.assertEqual(prompt.count(NO_TEST_LINE), 1)
        self.assertEqual(prompt.count(VIBE_EXISTING_DONT_RUN), 1)
        for rel in ("workers/vibe_review.sh", "workers/antigravity_review.sh",
                    "workers/claude_review.sh"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn(NO_TEST_LINE, text, rel)
            self.assertNotIn(VIBE_EXISTING_DONT_RUN, text, rel)
            self.assertIn("_review_prompt.sh", text, rel)

    def test_6_prompt_file_and_review_scripts_contain_line_once(self):
        r = self._make_runner()
        attempt_id = "worker_" + "b" * 12
        lease = {
            "attempt_id": attempt_id,
            "task_id": "t6",
            "kind": "worker",
            "provider": "codex",
            "project": "sandbox",
            "base_sha": self.base_sha,
            "task": "Small edit",
            "paths": "README.md",
            "acceptance": "",
            "work_limit": 60,
            "revisions": 1,
            "last_feedback": "previous issue",
            "lease_expires": time.time() + 60,
        }
        self.assertEqual(r.handle(lease), 0)
        prompt_text = (self.home / "attempts" / attempt_id / "prompt.txt").read_text(
            encoding="utf-8"
        )
        self.assertEqual(prompt_text.count(WORKER_TEST_LINE), 1)

        # every review adapter gets it from the one shared prompt
        shared = self._shared_review_prompt()
        self.assertEqual(shared.count(NO_TEST_LINE), 1)
        for rel in ("workers/vibe_review.sh", "workers/antigravity_review.sh",
                    "workers/claude_review.sh"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("_review_prompt.sh", text, rel)
            self.assertNotIn(NO_TEST_LINE, text, rel)


    def _runner_with(self, worker_body=None, review_body=None):
        """A runner whose adapters are the given bash bodies, so a test makes
        the adapter print exactly what it needs."""
        for path, body in ((self.worker_adapter, worker_body),
                           (self.review_adapter, review_body)):
            if body is None:
                continue
            path.write_text("#!/usr/bin/env bash\nset -u\n" + body, encoding="utf-8")
            path.chmod(0o755)
        return self._make_runner()

    def _posted(self, attempt_id, tail):
        return [body for path, body in self.queue.requests
                if path == "/v1/attempts/%s/%s" % (attempt_id, tail)]

    def test_7_review_timeout_with_a_verdict_is_not_benched(self):
        """state.timed_out (exit 124) with a verdict on stdout and a limit
        wording on stderr: the verdict wins, so the provider is not benched."""
        r = self._make_runner()
        attempt_id = "review_" + "4" * 12
        # No acceptance command: the reviewer adapter is the only run stubbed.
        lease = self._review_lease(attempt_id, acceptance="")
        stdout = b'{"verdict": "pass", "reason": "reads correctly"}\n'
        stderr = b"openai.RateLimitError: Rate limit exceeded\n"

        def fake_run_adapter(proc, work_limit, state):
            # Reap the stub adapter and close its pipes (the real collector
            # does both), then report the timeout the test is about.
            proc.wait(timeout=30)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()
            state.timed_out = True
            return stdout, stderr, 124

        r._run_adapter = fake_run_adapter
        self.assertEqual(r.handle(lease), 0)
        self.assertEqual(self._posted(attempt_id, "limit"), [])
        posted = self._posted(attempt_id, "review")
        self.assertEqual(len(posted), 1)
        self.assertEqual((posted[0]["verdict"], posted[0]["reason"]),
                         ("retry", "review timeout"))

    def test_8_review_failure_with_limit_stderr_benches_the_printed_reset(self):
        """The other side of the gate: a failed review with no verdict whose
        provider error line names a reset benches until that time."""
        expected = next_nine_thirty_one_utc()
        r = self._runner_with(
            review_body='echo "429 Too Many Requests. try again at 9:31 PM (UTC)" >&2\nexit 1\n')
        attempt_id = "review_" + "5" * 12
        lease = self._review_lease(attempt_id, acceptance="true")
        self.assertEqual(r.handle(lease), 0)
        limits = self._posted(attempt_id, "limit")
        self.assertEqual(len(limits), 1)
        self.assertLess(
            abs(limits[0]["until"] - (expected + 60)), 120,
            "benched until %s UTC, expected about %s UTC"
            % (time.strftime("%Y-%m-%d %H:%M", time.gmtime(limits[0]["until"])),
               time.strftime("%Y-%m-%d %H:%M", time.gmtime(expected + 60))))
        self.assertEqual(self._posted(attempt_id, "review"), [])

    def test_9_worker_prose_about_limits_does_not_bench(self):
        """A worker that merely writes about rate limits is not a usage limit
        (issue #24): no bench, the run is reported instead."""
        body = ('echo \'The mock returns {"error": "rate limit exceeded"} in api.py\'\n'
                'echo "Rate limit handling is missing"\n'
                'echo "Rate limiter tests failed"\n'
                'echo \'  File "x.py", line 429, in f\' >&2\n'
                'exit 1\n')
        r = self._runner_with(worker_body=body)
        attempt_id = "worker_" + "c" * 12
        lease = {
            "attempt_id": attempt_id,
            "task_id": "t9",
            "kind": "worker",
            "provider": "codex",
            "project": "sandbox",
            "base_sha": self.base_sha,
            "task": "Update README",
            "paths": "README.md",
            "acceptance": "",
            "work_limit": 60,
            "revisions": 0,
            "last_feedback": None,
            "lease_expires": time.time() + 60,
        }
        self.assertEqual(r.handle(lease), 0)
        self.assertEqual(self._posted(attempt_id, "limit"), [])
        self.assertEqual(len(self._posted(attempt_id, "result")), 1)

    def test_10_reached_your_limit_benches_on_either_stream(self):
        """A "you've reached your <x> limit" or "limit will reset" wording names
        a real provider limit on stderr and as the CLI's whole-line stdout
        notice (both are wordings the pre-#24 matcher also caught)."""
        wordings = (
            "You've reached your usage limit",
            "You\u2019ve reached your plan limit",
            "Your limit will reset at 3pm",
        )
        for text in wordings:
            with self.subTest(stream="stderr", text=text):
                self.assertEqual(runner.limit_error_lines("", text), [text])
            with self.subTest(stream="stdout", text=text):
                self.assertEqual(runner.limit_error_lines(text, ""), [text])

    def test_10b_a_bare_youve_hit_your_limit_benches_on_either_stream(self):
        """The CLI's own notice has no word between "your" and "limit": it still
        names a real provider limit on stderr and as the CLI's whole-line stdout
        notice, in runner.py and in fleet.py alike."""
        import fleet
        wordings = (
            "You've hit your limit \u00b7 resets 3pm",
            "You\u2019ve hit your limit \u00b7 resets 3pm",
            "You have hit your limit \u00b7 resets 3pm",
            "You've reached your limit \u00b7 resets 3pm",
            "You've hit your limit",
        )
        for module in (runner, fleet):
            for text in wordings:
                with self.subTest(module=module.__name__, stream="stderr", text=text):
                    self.assertEqual(module.limit_error_lines("", text), [text])
                with self.subTest(module=module.__name__, stream="stdout", text=text):
                    self.assertEqual(module.limit_error_lines(text, ""), [text])

    def test_10c_a_quoted_bare_limit_notice_is_prose(self):
        """The same words quoted in a sentence a worker wrote stay prose on both
        streams, so no provider is benched for them."""
        import fleet
        prose = 'The mock says "You\'ve hit your limit" in api.py'
        for module in (runner, fleet):
            with self.subTest(module=module.__name__, stream="stdout"):
                self.assertEqual(module.limit_error_lines(prose, ""), [])
            with self.subTest(module=module.__name__, stream="stderr"):
                self.assertEqual(module.limit_error_lines("", prose), [])

    def test_11_stdout_prose_about_the_reset_notice_does_not_bench(self):
        """The same words inside a sentence on stdout are model prose: the
        notice has to start the line, so a quoted or discussed wording never
        benches the provider."""
        prose = (
            "the error says limit will reset",
            "the log says you've reached your usage limit",
            "If you've reached your plan limit the CLI exits here",
            'The mock returns "Your limit will reset at 3pm" in api.py',
        )
        for text in prose:
            with self.subTest(text=text):
                self.assertEqual(runner.limit_error_lines(text, ""), [])
    def test_12_stderr_needs_a_provider_prefix_or_notice(self):
        """stderr counts only when the line opens with the CLI's own error
        prefix, one of the CLI's own notices, or is a whole line of JSON
        carrying an error (issue #24)."""
        cases = (
            "Your weekly usage limit will reset at 3pm",
            "Your 5-hour usage limit will reset at 3pm",
            "HTTP/1.1 429 Too Many Requests",
            "Error code: 429 - {'error': {'message': 'Rate limit exceeded'}}",
            '{"type": "error", "error": "rate limit exceeded"}',
            "Rate exceeded. Please try again in 5 minutes.",
        )
        for text in cases:
            with self.subTest(text=text):
                self.assertEqual(runner.limit_error_lines("", text), [text])

    def test_13_stderr_prose_and_tracebacks_never_bench(self):
        """A worker's or reviewer's own stderr -- a traceback frame, a failing
        assertion, a grep hit, a line of a patch, or prose about limits -- names
        no provider limit."""
        cases = (
            "Error handling for rate limit exceeded is missing",
            "errors.py:12: rate limit exceeded branch untested",
            "Exceptions like rate limit exceeded are retried",
            "AssertionError: 'rate limit exceeded' not found",
            '  File "test_api.py", line 42, in test_retry: assert "quota exhausted" in msg',
            "warning: rate limit exceeded handler not covered",
            '+    raise RuntimeError("429 too many requests")',
            "the error says limit will reset",
            'The mock returns "You\'ve reached your usage limit" in api.py',
            "Checking rate limit exceeded handling in client.py",
        )
        for text in cases:
            with self.subTest(text=text):
                self.assertEqual(runner.limit_error_lines("", text), [])

    def test_14_worker_stderr_prose_about_limits_does_not_bench(self):
        """The end-to-end gate: a worker that only writes about rate limits on
        stderr (a traceback, a failed assertion, a grep hit) is not a usage
        limit, so the provider is not benched and the run is reported."""
        body = ('echo "AssertionError: \'rate limit exceeded\' not found" >&2\n'
                'echo "errors.py:12: rate limit exceeded branch untested" >&2\n'
                'echo "  File \\"test_api.py\\", line 42, in test_retry: '
                'assert \\"quota exhausted\\" in msg" >&2\n'
                'echo "the error says limit will reset" >&2\n'
                'exit 1\n')
        r = self._runner_with(worker_body=body)
        attempt_id = "worker_" + "e" * 12
        lease = {
            "attempt_id": attempt_id,
            "task_id": "t14",
            "kind": "worker",
            "provider": "codex",
            "project": "sandbox",
            "base_sha": self.base_sha,
            "task": "Update README",
            "paths": "README.md",
            "acceptance": "",
            "work_limit": 60,
            "revisions": 0,
            "last_feedback": None,
            "lease_expires": time.time() + 60,
        }
        self.assertEqual(r.handle(lease), 0)
        self.assertEqual(self._posted(attempt_id, "limit"), [])
        self.assertEqual(len(self._posted(attempt_id, "result")), 1)


if __name__ == "__main__":
    unittest.main()
