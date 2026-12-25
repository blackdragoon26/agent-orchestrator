"""Behavioral tests for the Daily driver section and privacy rules in USAGE.md."""

import argparse
import re
import unittest
from pathlib import Path

import fleet_queue_cli

ROOT = Path(__file__).resolve().parent
USAGE_PATH = ROOT / "USAGE.md"
DAILY_HEADING = "## Daily driver: the shared queue from your laptop"
#: What USAGE.md puts right after the Daily driver section -- the doc's own
#: table of contents order -- and the reference section that follows later.
NEXT_HEADING = "## fleet tui (interactive dashboard)"
SUBCOMMANDS_HEADING = "## fleet.py subcommands"

_IPV4_RE = re.compile(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?![\d.])")
_ALLOWED_IPV4 = frozenset({"127.0.0.1", "0.0.0.0"})
_NTFY_TOPIC_RE = re.compile(r"ntfy\.sh/\S+", re.IGNORECASE)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def _extract_daily_section(doc):
    """Return the Daily driver section text from its heading up to the next H2."""
    pattern = re.compile(r"^" + re.escape(DAILY_HEADING) + r"$", re.MULTILINE)
    matches = list(pattern.finditer(doc))
    if len(matches) != 1:
        raise AssertionError(
            "expected %r exactly once, found %d" % (DAILY_HEADING, len(matches))
        )
    start = matches[0].start()
    next_h2 = re.search(r"^## ", doc[matches[0].end():], re.MULTILINE)
    if next_h2 is None:
        return doc[start:].rstrip("\n")
    end = matches[0].end() + next_h2.start()
    return doc[start:end].rstrip("\n")


def _collect_cli_subcommands(parser, prefix=()):
    """Discover leaf subcommands from an argparse parser without hard-coding."""
    commands = []
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, subparser in action.choices.items():
                nested = _collect_cli_subcommands(subparser, prefix + (name,))
                if nested:
                    commands.extend(nested)
                else:
                    commands.append(prefix + (name,))
    return commands


class TestUsageDaily(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.doc = USAGE_PATH.read_text(encoding="utf-8")
        cls.section = _extract_daily_section(cls.doc)

    def test_1_setup_once(self):
        for expected in (
            "bin/fleet",
            "PATH",
            "~/.fleet-client/config.json",
            '"url"',
            '"token_file"',
            '"projects_file"',
            "0600",
            "submit.token",
            "sha256",
            "tokens.json",
            '"submit"',
            "http://QUEUE_HOST:8787",
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, self.section)

    def test_2_daily_loop_block(self):
        blocks = re.findall(r"```sh\n(.*?)```", self.section, re.S)
        self.assertEqual(len(blocks), 1, "expected exactly one fenced sh block")
        block = blocks[0]
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        for prefix in (
            "fleet project add ",
            "fleet project list",
            "fleet submit ",
            "fleet submit-batch ",
            "fleet status",
            "fleet watch ",
            "fleet export ",
            "fleet cancel ",
        ):
            with self.subTest(prefix=prefix):
                self.assertTrue(
                    any(line == prefix or line.startswith(prefix) for line in lines),
                    "missing %r in daily loop sh block" % (prefix,),
                )
        apply_lines = [line for line in lines if line.startswith("fleet apply ")]
        self.assertTrue(
            any("--commit" not in line and "--onto-head" not in line for line in apply_lines),
            "expected a plain fleet apply example without --commit or --onto-head",
        )
        self.assertTrue(
            any("--commit" in line and " -m " in line for line in apply_lines),
            "expected a fleet apply --commit -m example",
        )
        self.assertTrue(
            any("--onto-head" in line for line in apply_lines),
            "expected a fleet apply --onto-head example",
        )

    def test_3_fleet_apply_checks(self):
        lower = self.section.lower()
        for expected in (
            "clean",
            "digest",
            "tree match",
            '"test"',
            "local projects file",
            "undo",
            "post-apply hooks",
            "after_apply",
            "staged",
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, lower)

    def test_4_phone_alerts(self):
        lower = self.section.lower()
        for expected in (
            "queue_notify.py",
            "ntfy",
            "0600",
            "--url-file",
            "task id",
            "status",
            "project",
            "command line",
            "log",
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, lower)

    def test_5_projects_on_runners(self):
        for expected in (
            "fleet project add",
            "--allowed-remotes",
            "--clone-dir",
            '"roles"',
            '"acceptance_prefix"',
            "nice",
            "CARGO_BUILD_JOBS",
            "auto-cloning",
            "--require-known-project",
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, self.section)

    def test_6_escalated_tasks(self):
        self.assertIn("fleet status --id", self.section)
        self.assertIn("self_review", self.section)
        self.assertIn("GET /v1/tasks/<id>", self.section)
        self.assertIn("new task id", self.section.lower())
        self.assertIn("fleet requeue", self.section)
        self.assertIn("cannot carry new feedback", self.section.lower())
        # fleet_queue_cli._print_task does not output last_feedback; ensure the
        # section does not inaccurately claim that it does.
        self.assertNotIn("last_feedback", self.section)

        # Verify the six subsections appear in the required order.
        markers = [
            "**Setup once.**",
            "**Daily loop.**",
            "**What `fleet apply` checks.**",
            "**Phone alerts.**",
            "**Projects on runners.**",
            "**Escalated tasks.**",
        ]
        positions = [self.section.index(marker) for marker in markers]
        self.assertEqual(positions, sorted(positions))

    def test_7_section_exists_once_and_within_limit(self):
        headings = re.findall(r"^## .+$", self.doc, re.MULTILINE)
        self.assertEqual(headings.count(DAILY_HEADING), 1)
        self.assertEqual(headings[0], DAILY_HEADING)
        self.assertGreaterEqual(len(headings), 2)
        self.assertEqual(headings[1], NEXT_HEADING)
        # the subcommand reference is still on the page, just below the TUI one
        self.assertIn(SUBCOMMANDS_HEADING, headings)
        lines = self.section.splitlines()
        self.assertEqual(lines[0], DAILY_HEADING)
        self.assertLessEqual(len(lines), 90)

    def test_8_every_cli_subcommand_documented(self):
        parser = fleet_queue_cli.build_parser()
        commands = _collect_cli_subcommands(parser)
        self.assertIn(("project", "add"), commands)
        self.assertIn(("project", "list"), commands)
        self.assertGreaterEqual(len(commands), 10)
        for cmd in commands:
            phrase = "fleet " + " ".join(cmd)
            pattern = re.compile(r"\b" + re.escape(phrase) + r"(?![\w-])")
            with self.subTest(command=phrase):
                self.assertRegex(self.section, pattern)

    def test_9_privacy_whole_usage_doc(self):
        ipv4_matches = _IPV4_RE.findall(self.doc)
        disallowed_ips = [ip for ip in ipv4_matches if ip not in _ALLOWED_IPV4]
        self.assertEqual(disallowed_ips, [], "disallowed IPv4 addresses: %r" % (disallowed_ips,))
        self.assertIsNone(_NTFY_TOPIC_RE.search(self.doc), "found ntfy.sh/<topic> in USAGE.md")
        lower = self.doc.lower()
        self.assertNotIn("vivobook", lower)
        self.assertNotIn("oracle", lower)
        self.assertNotIn("/home/", self.doc)
        self.assertNotIn("/Users/", self.doc)
        self.assertIsNone(_EMAIL_RE.search(self.doc), "found email address in USAGE.md")


if __name__ == "__main__":
    unittest.main()
