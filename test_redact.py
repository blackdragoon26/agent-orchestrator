"""Behavioral acceptance test for redact.py and docs/secrets-audit.md.
Run from the repo root: python3 -m unittest -v test_redact
"""
import importlib
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.getcwd())
ROOT = Path(os.getcwd())

SECRETS = {
    "openai": "sk-proj-" + "A1b2C3d4E5f6G7h8I9j0" * 2,
    "anthropic": "sk-ant-api03-" + "Zz9Yy8Xx7Ww6Vv5Uu4Tt" * 2,
    "github": "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8",
    "github_pat": "github_pat_11ABCDEFG0" + "x" * 40,
    "aws_key_id": "AKIA" + "IOSFODNN7EXAMPLE",
    "google": "AIza" + "SyD-abcdefghijklmnopqrstuvwxyz12345",
    "slack": "xo" + "xb-123456789012-1234567890123-" + "AbCdEfGhIjKlMnOpQrStUvWx",
    "jwt": "eyJhbGciOiJIUzI1NiJ9" + ".eyJzdWIiOiIxMjM0NTY3ODkwIn0" + ".dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
}
BENIGN = [
    "scikit-learn uses sk-learn style names",
    "commit 3f786850e387550fdab836ed7e6dc881de23001b fixed it",
    "the tokenizer splits words; password reset emails are sent",
    "AKIA is a prefix but AKIA123 is too short",
    "ghp_short",
    "See https://chatgpt.com/settings/usage or try again at 9:31 PM.",
    'server.token = os.environ.get("FLEET_TOKEN", "").encode()',
    "password = getpass.getpass(prompt)",
    "api_key = load_api_key_from_config(path)",
    "task-2026-12-07-secrets-audit and desk-2026-12-07-notes-for-review",
    "risk-assessment-for-the-quarterly-planning-cycle",
]


class RedactTest(unittest.TestCase):
    def setUp(self):
        import redact
        self.r = importlib.reload(redact)

    def test_known_secret_shapes_masked(self):
        for kind, secret in SECRETS.items():
            with self.subTest(kind=kind):
                out = self.r.redact(f"before {secret} after")
                self.assertNotIn(secret, out)
                self.assertIn("[REDACTED", out)
                self.assertTrue(out.startswith("before ") and out.endswith(" after"), out)

    def test_assignments_and_headers(self):
        cases = [
            ("api_key=Zq8fK2mVx91LpQ", "Zq8fK2mVx91LpQ", "api_key="),
            ('"password": "hunter2hunter2"', "hunter2hunter2", '"password"'),
            ("Authorization: Bearer abc.def-ghi_jkl123456", "abc.def-ghi_jkl123456", "Authorization: Bearer "),
            ("aws_secret_access_key = wJalrXUtnFEMI/" + "K7MDENG/bPxRfiCYEXAMPLEKEY", "wJalrXUtnFEMI", "aws_secret_access_key"),
            ("export GITHUB_TOKEN=gho_" + "q" * 36, "gho_" + "q" * 36, "GITHUB_TOKEN="),
            ('{"password":\n  "hunter2hunter2"}', "hunter2hunter2", '"password"'),
            ("password=ab[c]defgh123", "defgh123", "password="),
        ]
        for text, secret, kept in cases:
            with self.subTest(text=text):
                out = self.r.redact(text)
                self.assertNotIn(secret, out)
                self.assertIn(kept, out)

    def test_private_key_block(self):
        block = ("-----BEGIN OPENSSH " + "PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAA\nQUJDREVGR0hJSktMTU5PUA==\n"
                 "-----END OPENSSH " + "PRIVATE KEY-----")
        out = self.r.redact(f"key:\n{block}\ndone")
        self.assertNotIn("b3BlbnNzaC1rZXktdjEAAAAA", out)
        self.assertNotIn("QUJDREVGR0hJSktMTU5PUA", out)
        self.assertIn("done", out)

    def test_benign_text_untouched(self):
        for text in BENIGN:
            with self.subTest(text=text):
                self.assertEqual(self.r.redact(text), text)

    def test_a_google_key_ending_in_a_separator_is_masked(self):
        # '-' is not a word character: a trailing \b would pass a key ending in
        # one by, because the boundary it wants is the one after a non-word
        # char. '_' is a word character, but the guard refuses a longer run of
        # key characters instead, so both separators stay caught.
        for tail in ("-", "_"):
            with self.subTest(tail=tail):
                secret = "AIza" + "A1" * 17 + tail
                self.assertEqual(len(secret), 39)
                out = self.r.redact(f"key {secret} here")
                self.assertNotIn(secret, out)
                self.assertIn("key ", out)
                self.assertIn(" here", out)

    def test_sk_beside_a_separator_is_masked_and_inside_a_word_is_not(self):
        body = "A1b2C3d4E5f6G7h8"
        for glue in ("_", "-"):
            with self.subTest(glue=glue):
                secret = "sk-" + body
                out = self.r.redact(f"v{glue}{secret} tail")
                self.assertNotIn(secret, out)
                self.assertIn(" tail", out)
        for text in ("slug = task-2026-12-07-secrets-audit",
                     "risk-assessment-for-the-quarterly-planning-cycle",
                     "desk-2026-12-07-notes-for-review-please"):
            with self.subTest(text=text):
                self.assertEqual(self.r.redact(text), text)

    def test_an_aws_key_id_glued_to_a_character_is_masked(self):
        secret = "AKIA" + "IOSFODNN7EXAMPLE"
        for glue in ("x", "_", "-"):
            with self.subTest(glue=glue):
                out = self.r.redact(f"{glue}{secret} tail")
                self.assertNotIn(secret, out)
                self.assertIn(" tail", out)
        # a longer uppercase run is a different shape, not a key
        longer = secret + "Z"
        self.assertEqual(self.r.redact(longer), longer)

    def test_pkcs8_and_other_pem_labels(self):
        for label in ("", "RSA ", "EC ", "OPENSSH ", "ENCRYPTED "):
            with self.subTest(label=label):
                block = (f"-----BEGIN {label}" + "PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n"
                         f"-----END {label}" + "PRIVATE KEY-----")
                out = self.r.redact(f"a\n{block}\nb")
                self.assertNotIn("MIIEvQIBADANBgkqhkiG9w0BAQEFAASC", out)
                self.assertTrue(out.startswith("a\n") and out.endswith("\nb"), out)

    def test_idempotent(self):
        text = " ".join(SECRETS.values()) + " api_key=Zq8fK2mVx91LpQ"
        once = self.r.redact(text)
        self.assertEqual(self.r.redact(once), once)

    def test_large_input_is_fast(self):
        text = ("x" * 999 + "\n") * 1000 + SECRETS["github"] + ("a=" * 50000)
        start = time.time()
        out = self.r.redact(text)
        self.assertLess(time.time() - start, 3.0)
        self.assertNotIn(SECRETS["github"], out)

    def test_adversarial_inputs_are_linear(self):
        for text in ("eyJ-" * 80000, "eyJ" + "a." * 100000, "sk-" * 100000, "password=" * 40000,
                     "-----BEGIN RSA " + "PRIVATE KEY-----\n" + "A" * 300000, "Bearer " * 50000):
            with self.subTest(text=text[:20]):
                start = time.time()
                self.r.redact(text)
                self.assertLess(time.time() - start, 3.0)

    def test_scan_cli_reports_without_printing_secrets(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "sub").mkdir()
            (d / "sub" / "exit.json").write_text('{"stderr_tail": "token ' + SECRETS["github"] + '"}')
            (d / "clean.log").write_text("nothing to see\n")
            before = {p: p.read_bytes() for p in d.rglob("*") if p.is_file()}
            r = subprocess.run([sys.executable, "redact.py", "--scan", str(d)], cwd=ROOT,
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 1, r.stderr)
            self.assertIn("exit.json", r.stdout)
            self.assertNotIn("clean.log", r.stdout)
            self.assertNotIn(SECRETS["github"], r.stdout + r.stderr)
            self.assertEqual({p: p.read_bytes() for p in d.rglob("*") if p.is_file()}, before)
            (d / "sub" / "exit.json").write_text("{}")
            r = subprocess.run([sys.executable, "redact.py", "--scan", str(d)], cwd=ROOT,
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_audit_doc_covers_every_store(self):
        doc = (ROOT / "docs" / "secrets-audit.md").read_text()
        for store in ("start.json", "exit.json", "stdout_tail", "review_input.json", "candidate.patch",
                      "live/", "burn.log", "events.jsonl", "lessons.md", "budget.db", "export", "status_page",
                      "redact.py", "SSH_AUTH_SOCK"):
            with self.subTest(store=store):
                self.assertIn(store, doc)


class LogLineTest(unittest.TestCase):
    """The live agents panel's lines: printable, secret-free and short."""

    def setUp(self):
        import redact
        self.r = importlib.reload(redact)

    def test_a_line_loses_its_secrets_control_characters_and_length(self):
        secret = SECRETS["openai"]
        line = self.r.sanitize_line("key " + secret + "\x00\x07 tail")
        self.assertNotIn(secret, line)
        self.assertNotIn("\x00", line)
        self.assertNotIn("\x07", line)
        self.assertIn("tail", line)
        long_line = self.r.sanitize_line("x" * 900)
        self.assertLessEqual(len(long_line), self.r.LOG_LINE_CHARS)
        self.assertTrue(long_line.endswith("..."))
        self.assertEqual(self.r.sanitize_line(None), "")

    def test_a_whole_ansi_sequence_goes_not_only_its_escape(self):
        line = self.r.sanitize_line(
            "\x1b[31mred\x1b[0m and \x1b[?25lhidden\x1b[2K")
        self.assertEqual(line, "red and hidden")
        # the 8-bit forms a terminal obeys too: every C1 control goes, the
        # 8-bit CSI (\x9b) and a bare C1 control included
        line = self.r.sanitize_line("a\x9b\x9dc\x80d")
        for code in ("\x9b", "\x9d", "\x80"):
            self.assertNotIn(code, line)
        self.assertIn("a", line)
        self.assertIn("c", line)
        self.assertIn("d", line)

    def test_a_narrow_limit_still_caps_the_line(self):
        for limit in (1, 2, 3, 4, 10):
            with self.subTest(limit=limit):
                line = self.r.sanitize_line("x" * 40, limit)
                self.assertLessEqual(len(line), limit)
                self.assertTrue(line)
        self.assertEqual(self.r.sanitize_line("abcdef", 3), "abc")
        self.assertEqual(self.r.sanitize_line("abcdef", 4), "a...")

    def test_a_blob_is_split_capped_and_emptied(self):
        lines = self.r.sanitize_lines("one\ntwo\n\nthree", max_lines=2)
        self.assertEqual(lines, ["two", "three"])
        self.assertEqual(self.r.sanitize_lines([], 10), [])
        self.assertEqual(self.r.sanitize_lines(["", "   "], 10), [])


if __name__ == "__main__":
    unittest.main()
