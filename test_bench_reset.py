"""Behavioral acceptance test: a provider that hits a usage limit is benched until the
reset time it prints, falling back to FLEET_COOLDOWN when no time can be parsed.
Run from the repo root: python3 -m unittest -v test_bench_reset
"""
import calendar
import importlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import fleet_testenv

ROOT = Path(os.getcwd())
# 2026-12-07 18:28:00 UTC
NOW = datetime(2026, 12, 7, 18, 28, tzinfo=timezone.utc).timestamp()
H, M = 3600, 60


def at(day, hh, mm):
    return datetime(2026, 12, day, hh, mm, tzinfo=timezone.utc).timestamp()


def next_nine_thirty_one():
    """Epoch of the next 9:31 PM in UTC.

    BenchTest launches fleet.py with TZ=UTC, so the expected time must be
    computed in UTC too (time.gmtime + calendar.timegm). Computing it in the
    host zone would be 19800 s off on an Asia/Kolkata host.
    """
    now = time.time()
    today = time.gmtime(now)
    target = calendar.timegm((today.tm_year, today.tm_mon, today.tm_mday, 21, 31, 0))
    return target if target > now else target + 24 * H


class ParseResetTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.old = {k: os.environ.get(k) for k in ("TZ", "FLEET_HOME")}
        os.environ["TZ"] = "UTC"
        os.environ["FLEET_HOME"] = cls.tmp.name
        time.tzset()
        sys.path.insert(0, str(ROOT))
        import fleet
        import runner
        cls.f = importlib.reload(fleet)
        cls.r = runner

    @classmethod
    def tearDownClass(cls):
        for k, v in cls.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        time.tzset()
        cls.tmp.cleanup()

    def p(self, text):
        return self.f.parse_reset(text, now=NOW)

    def test_clock_times(self):
        cases = {
            "You've hit your usage limit. Upgrade to Pro or try again at 9:31 PM.": at(7, 21, 31),
            "ERROR: You’ve hit your usage limit ... try again at 9:31 pm": at(7, 21, 31),
            "Error: usage limit on the 5-hour window. resets at 07:26": at(8, 7, 26),
            "try again at 21:31": at(7, 21, 31),
            "try again at 12:05 AM": at(8, 0, 5),
            "try again at 12:30 PM": at(8, 12, 30),
            "limit reached, resets at 18:28": at(8, 18, 28),
            "try again at 9:31 PM: quota renews then": at(7, 21, 31),
            "(try again at 9:31 pm)": at(7, 21, 31),
            "try again at 9:31PM, thanks": at(7, 21, 31),
            "ERROR: You’ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), visit https://chatgpt.com/settings/usage to purchase more credits or try again at Dec 8th, 2026 2:46 AM.": at(8, 2, 46),
            "try again at December 8, 2026 2:46 AM": at(8, 2, 46),
            "try again at Dec 9th 9:05 PM.": at(9, 21, 5),
            "try again at Dec 13th, 2026 10:00 AM": at(13, 10, 0),
            "You've hit your weekly usage limit. Try again at Dec 14th 6:00 PM.": at(14, 18, 0),
            "You've hit your limit \u00b7 resets 3pm": at(8, 15, 0),
        }
        for text, want in cases.items():
            with self.subTest(text=text):
                self.assertEqual(self.p(text), want)

    def test_relative_times(self):
        cases = {
            "Rate limited. Please try again in 2 hours 5 minutes.": NOW + 2 * H + 5 * M,
            "please try again in 45 minutes": NOW + 45 * M,
            "429 too many requests, try again in 20s": NOW + 20,
            "try again in 1h 30m": NOW + 90 * M,
            "weekly limit reached, try again in 5 days 12 hours": NOW + 5 * 24 * H + 12 * H,
            "try again in 5d 12h": NOW + 5 * 24 * H + 12 * H,
            "Your weekly limit resets in 6 days.": NOW + 6 * 24 * H,
            "try again in 1 day 2 hours 3 minutes": NOW + 26 * H + 3 * M,
        }
        for text, want in cases.items():
            with self.subTest(text=text):
                self.assertEqual(self.p(text), want)

    def test_unparseable_is_none(self):
        for text in ("usage limit reached", "You've hit your limit", "",
                     "resets at 25:99", "try again at 13:00 PM",
                     "try again at Feb 30, 2026 9:00 PM",
                     "try again in 0 minutes", "try again in 30 days"):
            with self.subTest(text=text):
                self.assertIsNone(self.p(text))

    def test_provider_zone_in_parentheses(self):
        # 2026-12-07 18:28 UTC is 23:58 in Calcutta, so 7:30 PM there is the
        # next day; the zone the CLI prints wins over the host's zone.
        cases = {
            "You've hit your session limit \u00b7 resets 7:30pm (Asia/Calcutta)": at(8, 14, 0),
            "Claude session limit reached, resets 9:00am (Asia/Calcutta)": at(8, 3, 30),
            "resets 7pm (UTC)": at(7, 19, 0),
            "resets at 7:30 pm": at(7, 19, 30),
        }
        for text, want in cases.items():
            with self.subTest(text=text):
                self.assertEqual(self.p(text), want)

    def test_other_legacy_zone_aliases_resolve(self):
        # The link names a CLI prints are not the canonical zone names, and a
        # host's tzdata may have dropped them: each is read as its canonical zone.
        cases = {
            "resets at 11:00pm (Europe/Kiev)": at(7, 21, 0),
            "resets 9:00am (Asia/Saigon)": at(8, 2, 0),
            "resets 11:00am (US/Pacific)": at(7, 19, 0),
            "resets 9:00pm (GMT)": at(7, 21, 0),
        }
        for text, want in cases.items():
            with self.subTest(text=text):
                self.assertEqual(self.p(text), want)

    def test_legacy_zone_resolves_when_the_host_lacks_the_link_name(self):
        """GitHub Actions' Ubuntu tzdata has no Asia/Calcutta: the printed zone
        must still win, or the bench lands in this host's local time (UTC)."""
        from zoneinfo import ZoneInfo as RealZoneInfo, ZoneInfoNotFoundError
        legacy = {"Asia/Calcutta", "Europe/Kiev", "Asia/Saigon", "US/Pacific", "GMT"}

        def host_without_link_names(name, key=None):
            if name in legacy:
                raise ZoneInfoNotFoundError(name)
            return RealZoneInfo(name) if key is None else RealZoneInfo(name, key)

        cases = {
            "You've hit your session limit \u00b7 resets 7:30pm (Asia/Calcutta)": at(8, 14, 0),
            "resets at 11:00pm (Europe/Kiev)": at(7, 21, 0),
            "resets 9:00am (Asia/Saigon)": at(8, 2, 0),
            "resets 11:00am (US/Pacific)": at(7, 19, 0),
            "resets 9:00pm (GMT)": at(7, 21, 0),
        }
        with mock.patch("zoneinfo.ZoneInfo", side_effect=host_without_link_names):
            for text, want in cases.items():
                with self.subTest(text=text):
                    self.assertEqual(self.p(text), want)

    def test_unknown_printed_zone_is_not_this_hosts_zone(self):
        # A zone this host cannot load is not readable at all: guessing this
        # host's local time would bench until the wrong moment, so no reset is
        # returned and the caller falls back to FLEET_COOLDOWN.
        for text in ("resets 7:30pm (Mars/Olympus)",
                     "try again at Dec 8th, 2026 2:46 AM (Mars/Olympus)"):
            with self.subTest(text=text):
                self.assertIsNone(self.p(text))

    def test_bare_numbers_are_not_clock_times_and_hide_no_reset(self):
        # "reset 3 amounts" is not 03:00, and the skipped match must not stop
        # the scan before the real "try again at 9:31 PM" that follows it.
        for text in ("reset 3 amounts", "reset 3 counters"):
            with self.subTest(text=text):
                self.assertIsNone(self.p(text))
                self.assertEqual(self.p(text + ", try again at 9:31 PM"), at(7, 21, 31))

    def test_clock_times_across_timezones_and_dst(self):
        saved_tz = os.environ.get("TZ")
        try:
            # Non-UTC, no-DST zone (IST = UTC+05:30).
            os.environ["TZ"] = "IST-5:30"
            time.tzset()
            # 2026-12-07 18:28 UTC == 2026-12-07 23:58 IST; 00:15 IST is 17 minutes later.
            self.assertEqual(self.f.parse_reset("resets at 00:15", now=NOW), NOW + 17 * M)

            # DST zone using a POSIX TZ rule (no tzdata dependency):
            # 2026-03-08 02:30 does not exist (spring forward); 2026-11-01 01:30 repeats (fall back).
            os.environ["TZ"] = "EST5EDT,M3.2.0,M11.1.0"
            time.tzset()
            before_gap = datetime(2026, 3, 8, 6, 0, tzinfo=timezone.utc).timestamp()  # 01:00 EST
            self.assertIsNone(self.f.parse_reset("try again at Mar 8, 2026 2:30 AM", now=before_gap))

            edt_130 = datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc).timestamp()  # 01:30 EDT
            est_130 = datetime(2026, 11, 1, 6, 30, tzinfo=timezone.utc).timestamp()  # 01:30 EST
            self.assertEqual(self.f.parse_reset("resets at 01:30", now=edt_130 - 600), edt_130)
            self.assertEqual(self.f.parse_reset("resets at 01:30", now=edt_130 + 600), est_130)
        finally:
            if saved_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = saved_tz
            time.tzset()

    def test_real_provider_messages_parse_in_both_modules(self):
        # 2026-12-29 00:00:00 UTC so 2026-12-29T12:00:00Z, 2027-01-01 00:00 UTC,
        # and Jan 2 at 10:00 AM UTC all sit inside the 8-day reset window.
        now = datetime(2026, 12, 29, 0, 0, tzinfo=timezone.utc).timestamp()
        cases = (
            # Mistral Vibe
            ("Error: Your plan's monthly included Vibe usage is used up \u00b7 "
             "resets 2027-01-01 00:00 UTC. Enable pay-as-you-go to keep going.",
             datetime(2027, 1, 1, 0, 0, tzinfo=timezone.utc).timestamp()),
            # Google Antigravity / Gemini (agy)
            ("agy: 429 RESOURCE_EXHAUSTED: quota exhausted", None),
            ("Error: RESOURCE_EXHAUSTED: You have exhausted your capacity on this model. "
             "Your quota will reset after 2h15m.",
             now + 2 * H + 15 * M),
            ("Error: Model quota limit reached. Quota will reset after 3h 20m.",
             now + 3 * H + 20 * M),
            ("RESOURCE_EXHAUSTED: Quota exceeded for model Gemini Neon (High). "
             "Resets at 2026-12-29T12:00:00Z",
             datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc).timestamp()),
            ("agy: error: model quota exhausted, resets in 45m",
             now + 45 * M),
            ('{"event": "result", "result": {"status": "RESOURCE_EXHAUSTED", '
             '"error": "quota exhausted"}}', None),
            # Claude (2026-12-29 00:00 UTC == 05:30 IST -> 7pm IST == 13:30 UTC)
            ("You've hit your limit \u00b7 resets 7pm (Asia/Calcutta)",
             datetime(2026, 12, 29, 13, 30, tzinfo=timezone.utc).timestamp()),
            ("You've hit your 5-hour limit \u00b7 resets 9:30pm (UTC)",
             datetime(2026, 12, 29, 21, 30, tzinfo=timezone.utc).timestamp()),
            ("claude: 429 RESOURCE_EXHAUSTED: usage limit reached", None),
            ("Error: You have reached your weekly limit. Resets Jan 2 at 10:00 AM UTC",
             datetime(2027, 1, 2, 10, 0, tzinfo=timezone.utc).timestamp()),
        )
        for module in (self.f, self.r):
            for text, want in cases:
                with self.subTest(module=module.__name__, text=text):
                    self.assertEqual(module.parse_reset(text, now=now), want)

    def test_iso_after_and_bare_zone_variants_in_both_modules(self):
        now = datetime(2026, 12, 29, 0, 0, tzinfo=timezone.utc).timestamp()
        cases = (
            ("resets 2026-12-29 12:30:15 UTC",
             datetime(2026, 12, 29, 12, 30, 15, tzinfo=timezone.utc).timestamp()),
            ("try again at 2026-12-29 12:30 GMT",
             datetime(2026, 12, 29, 12, 30, tzinfo=timezone.utc).timestamp()),
            ("resets at 2026-12-29 12:30 Z",
             datetime(2026, 12, 29, 12, 30, tzinfo=timezone.utc).timestamp()),
            ("resets 2026-12-29 18:00 (Asia/Calcutta)",
             datetime(2026, 12, 29, 12, 30, tzinfo=timezone.utc).timestamp()),
            ("resets at 2026-12-29T18:00:00+05:30",
             datetime(2026, 12, 29, 12, 30, tzinfo=timezone.utc).timestamp()),
            ("resets at 2026-12-29T04:30:00-08:00",
             datetime(2026, 12, 29, 12, 30, tzinfo=timezone.utc).timestamp()),
            ("resets 2026-12-29 12:30",
             datetime(2026, 12, 29, 12, 30, tzinfo=timezone.utc).timestamp()),
            ("resets after 1h 30m", now + 90 * M),
            ("Resets Jan 2 at 10:00 AM GMT",
             datetime(2027, 1, 2, 10, 0, tzinfo=timezone.utc).timestamp()),
            ("resets 2026-12-29 12:30 (Mars/Olympus)", None),
            ("resets 2027-02-30 12:30 UTC", None),
            ("resets 2027-01-15 00:00 UTC", None),  # beyond 8-day window
        )
        for module in (self.f, self.r):
            for text, want in cases:
                with self.subTest(module=module.__name__, text=text):
                    self.assertEqual(module.parse_reset(text, now=now), want)


class LimitWordingTest(unittest.TestCase):
    """The wordings that name a real provider limit, and the prose that does
    not: a worker's or a reviewer's own words must never bench a provider."""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(ROOT))
        import fleet
        cls.f = fleet

    def test_stderr_wordings_bench(self):
        cases = (
            "stream error: exceeded retry limit, last status: 429 Too Many Requests",
            "openai.RateLimitError: Rate limit exceeded",
            "Rate limited. Please try again in 2 hours",
            "HTTP 429 Too Many Requests",
            "quota exhausted",
            "You have hit your weekly limit.",
            "You've hit your session limit",
            "You\u2019ve hit your 5-hour limit",
            "You've reached your usage limit",
            "You\u2019ve reached your plan limit",
            "Your limit will reset at 3pm",
            "Claude usage limit reached",
            "Claude opus limit reached",
            "Claude sonnet limit exceeded",
            "usage limit reached",
            "overloaded_error",
            "please try again in 5 minutes",
            "Rate exceeded. Please try again in 5 minutes.",
        )
        for text in cases:
            with self.subTest(text=text):
                self.assertEqual(self.f.limit_error_lines("", text), [text])

    def test_stderr_provider_prefixes_and_notices_bench(self):
        # stderr needs the CLI's own error prefix, one of the CLI's own notices,
        # or to be a whole line of JSON carrying an error (issue #24).
        cases = (
            "Your weekly usage limit will reset at 3pm",
            "Your 5-hour usage limit will reset at 3pm",
            "HTTP/1.1 429 Too Many Requests",
            "Error code: 429 - {'error': {'message': 'Rate limit exceeded'}}",
            '{"type": "error", "error": "rate limit exceeded"}',
        )
        for text in cases:
            with self.subTest(text=text):
                self.assertEqual(self.f.limit_error_lines("", text), [text])

    def test_stderr_prose_and_tracebacks_never_bench(self):
        # A worker's or a reviewer's own stderr: a traceback frame, a failing
        # assertion, a grep hit, a line of a patch, or prose about limits. None
        # of these is a provider limit, so the provider is not benched for them.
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
                self.assertEqual(self.f.limit_error_lines("", text), [])

    def test_stdout_provider_notices_bench(self):
        cases = (
            "ERROR: You've hit your usage limit. try again at 9:31 PM",
            "You've hit your session limit \u00b7 resets 7:30pm (Asia/Calcutta)",
            "You've reached your usage limit. try again at 9:31 PM",
            "You\u2019ve reached your plan limit",
            "Your limit will reset at 3pm",
            "429 Too Many Requests",
            "429 too many requests: please wait",
            '{"type": "error", "error": "rate limit exceeded"}',
            '{"error": "quota exceeded"}',
        )
        for text in cases:
            with self.subTest(text=text):
                self.assertEqual(self.f.limit_error_lines(text, ""), [text])

    def test_stdout_prose_never_benches(self):
        # Model text that merely mentions a limit, on stdout. The JSON here is
        # quoted inside a sentence, so it is prose, not an error object.
        cases = (
            'The mock returns {"error": "rate limit exceeded"} in api.py',
            "Rate limit handling is missing",
            "Rate limiter tests failed",
            "the usage limit constant",
            "quota tests pass",
            "rate limit",
            "the error says limit will reset",
            "the log says you've reached your usage limit",
            'The mock returns "Your limit will reset at 3pm" in api.py',
        )
        for text in cases:
            with self.subTest(text=text):
                self.assertEqual(self.f.limit_error_lines(text, ""), [])

    def test_bare_words_are_not_a_limit_on_either_stream(self):
        # These name no provider limit at all, so not even stderr reads them as
        # one: a stderr line is one only when it opens with the CLI's own error
        # prefix, one of the CLI's notices, or is a whole line of JSON carrying
        # an error.
        cases = (
            "Rate limit handling is missing",
            "Rate limiter tests failed",
            '  File "x.py", line 429, in f',
            "the usage limit constant",
            "quota tests pass",
            "rate limit",
        )
        for text in cases:
            with self.subTest(text=text):
                self.assertEqual(self.f.limit_error_lines("", text), [])

    def test_a_bare_youve_hit_your_limit_benches_on_either_stream(self):
        # The CLI's notice has no word between "your" and "limit": it still
        # names a real provider limit on stderr and as the CLI's own whole-line
        # stdout notice, in fleet.py and in runner.py alike.
        import runner
        wordings = (
            "You've hit your limit \u00b7 resets 3pm",
            "You\u2019ve hit your limit \u00b7 resets 3pm",
            "You have hit your limit \u00b7 resets 3pm",
            "You've reached your limit \u00b7 resets 3pm",
            "You've hit your limit",
        )
        for module in (self.f, runner):
            for text in wordings:
                with self.subTest(module=module.__name__, stream="stderr", text=text):
                    self.assertEqual(module.limit_error_lines("", text), [text])
                with self.subTest(module=module.__name__, stream="stdout", text=text):
                    self.assertEqual(module.limit_error_lines(text, ""), [text])

    def test_unprefixed_qualified_reset_notices_bench_in_both_modules(self):
        # A CLI prints the qualifier in front of "limit" without any "your":
        # "Weekly limit will reset at 3pm", "Usage limit will reset at 3pm",
        # "5-hour limit will reset at 3pm", and the multi-word "your" forms a
        # CLI prints with a long qualifier ("Your Claude Opus weekly limit will
        # reset at 3pm"). fleet.py and runner.py read every one of them on both
        # streams, and ordinary prose that merely mentions one stays prose.
        import runner
        notices = (
            "Your 5 hour usage limit will reset at 3pm",
            "Your Claude Opus weekly limit will reset at 3pm",
            "Weekly limit will reset at 3pm",
            "Usage limit will reset at 3pm",
            "5-hour limit will reset at 3pm",
            "5 hour usage limit will reset at 3pm",
            "Session limit will reset at 3pm",
            "Limit will reset at 3pm",
        )
        prose = (
            "The limit will reset at 3pm",
            "The API limit will reset at 3pm",
            "This rate limit will reset at 3pm",
            "I think the API limit will reset at 3pm",
        )
        for module in (self.f, runner):
            for text in notices:
                with self.subTest(module=module.__name__, stream="stdout",
                                  text=text):
                    self.assertEqual(module.limit_error_lines(text, ""), [text])
                with self.subTest(module=module.__name__, stream="stderr",
                                  text=text):
                    self.assertEqual(module.limit_error_lines("", text), [text])
            for text in prose:
                with self.subTest(module=module.__name__, stream="stdout",
                                  prose=text):
                    self.assertEqual(module.limit_error_lines(text, ""), [])
                with self.subTest(module=module.__name__, stream="stderr",
                                  prose=text):
                    self.assertEqual(module.limit_error_lines("", text), [])

    def test_bracketed_and_timestamped_prefixes_bench_in_both_modules(self):
        # A CLI decorates its own limit error however its logger likes: a
        # bracketed "[API Error: ...]", an ISO stamp in front of a logger name,
        # a bracketed ERROR behind a stamp, or a bracketed log timestamp.
        # fleet.py and runner.py read all of them alike, and still refuse the
        # prose and the traceback that only mention a limit.
        import runner
        detected = (
            "[API Error: 429 Too Many Requests]",
            "2026-01-01T00:00:00Z ERROR client: rate limit exceeded",
            "2026-01-01T00:00:00Z [ERROR] 429 Too Many Requests",
            "[2026-01-01 00:00:00] ERROR: rate limit exceeded",
        )
        rejected = (
            "Error handling for rate limit exceeded: see docs",
            "raise ValueError('rate limit exceeded')",
        )
        for module in (self.f, runner):
            for text in detected:
                with self.subTest(module=module.__name__, text=text):
                    self.assertEqual(module.limit_error_lines("", text), [text])
            with self.subTest(module=module.__name__, stream="stdout"):
                text = "[API Error: 429 Too Many Requests]"
                self.assertEqual(module.limit_error_lines(text, ""), [text])
            for text in rejected:
                with self.subTest(module=module.__name__, text=text):
                    self.assertEqual(module.limit_error_lines("", text), [])
                    self.assertEqual(module.limit_error_lines(text, ""), [])

    def test_a_quoted_bare_limit_notice_is_prose_on_either_stream(self):
        # The same words quoted inside a sentence a worker wrote stay prose, so
        # no provider is benched for them, on either stream.
        import runner
        prose = 'The mock says "You\'ve hit your limit" in api.py'
        for module in (self.f, runner):
            with self.subTest(module=module.__name__, stream="stdout"):
                self.assertEqual(module.limit_error_lines(prose, ""), [])
            with self.subTest(module=module.__name__, stream="stderr"):
                self.assertEqual(module.limit_error_lines("", prose), [])

    def test_real_provider_messages_detect_in_both_modules(self):
        import runner
        stderr_cases = (
            # Mistral Vibe
            "Error: Your plan's monthly included Vibe usage is used up \u00b7 "
            "resets 2027-01-01 00:00 UTC. Enable pay-as-you-go to keep going.",
            "Your plan's monthly included Vibe usage is used up \u00b7 "
            "resets 2027-01-01 00:00 UTC. Enable pay-as-you-go to keep going.",
            # Google Antigravity / Gemini (agy)
            "agy: 429 RESOURCE_EXHAUSTED: quota exhausted",
            "Error: RESOURCE_EXHAUSTED: You have exhausted your capacity on this model. "
            "Your quota will reset after 2h15m.",
            "Error: Model quota limit reached. Quota will reset after 3h 20m.",
            "RESOURCE_EXHAUSTED: Quota exceeded for model Gemini Neon (High). "
            "Resets at 2026-12-29T12:00:00Z",
            "agy: error: model quota exhausted, resets in 45m",
            # Claude
            "claude: 429 RESOURCE_EXHAUSTED: usage limit reached",
            "Error: You have reached your weekly limit. Resets Jan 2 at 10:00 AM UTC",
            # Other CLI prefixes & credit wordings
            "vibe: insufficient credits",
            "codex: out of credits",
        )
        stdout_cases = (
            '{"event": "result", "result": {"status": "RESOURCE_EXHAUSTED", "error": "quota exhausted"}}',
            '{"event": "result", "result": {"status": "RESOURCE_EXHAUSTED"}}',
            "You've hit your limit \u00b7 resets 7pm (Asia/Calcutta)",
            "You've hit your 5-hour limit \u00b7 resets 9:30pm (UTC)",
            "Your plan's monthly included Vibe usage is used up \u00b7 resets 2027-01-01 00:00 UTC.",
            "RESOURCE_EXHAUSTED: Quota exceeded for model Gemini Neon (High). Resets at 2026-12-29T12:00:00Z",
        )
        rejected = (
            '{"event": "result", "result": {"status": "ok", "output": "quota exhausted"}}',
            'The mock returns "RESOURCE_EXHAUSTED: quota exhausted" in api.py',
            'The doc mentions "Your plan\'s monthly included Vibe usage is used up"',
            "Handling RESOURCE_EXHAUSTED errors in client.py",
        )
        for module in (self.f, runner):
            for text in stderr_cases:
                with self.subTest(module=module.__name__, stream="stderr", text=text):
                    self.assertEqual(module.limit_error_lines("", text), [text])
            for text in stdout_cases:
                with self.subTest(module=module.__name__, stream="stdout", text=text):
                    self.assertEqual(module.limit_error_lines(text, ""), [text])
            for text in rejected:
                with self.subTest(module=module.__name__, rejected=text):
                    self.assertEqual(module.limit_error_lines(text, ""), [])
                    self.assertEqual(module.limit_error_lines("", text), [])


class BenchTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="bench-")
        self.addCleanup(tmp.cleanup)
        self.t = Path(tmp.name).resolve()
        self.home = self.t / "home"
        self.repo = self.t / "repo"
        self.adapters = self.t / "adapters"
        self.adapters.mkdir()
        (self.t / "wt").mkdir()
        excl = self.t / "exclusions.json"
        excl.write_text(json.dumps({"paths": [], "processes": [], "placeholders": []}))
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k != "BASH_ENV"}
        env.update(TZ="UTC", FLEET_HOME=str(self.home), FLEET_EXCLUSIONS=str(excl),
                   FLEET_MEMORY_DIR=str(self.t / "mem"), TMPDIR=str(self.t / "wt"), FLEET_COOLDOWN="1",
                   ORCH_WORKER_CMD=str(ROOT / "workers" / "stub_worker.sh"),
                   ORCH_REVIEW_CMD=str(ROOT / "workers" / "stub_review.sh"),
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                   GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
        self.env = fleet_testenv.guard(self.t, env)
        self.addCleanup(lambda: self.assertFalse(fleet_testenv.real_cli_called(self.t), "a real model CLI was invoked"))
        self.repo.mkdir()
        for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "seed"]):
            subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True, capture_output=True)

    def adapter(self, name, body):
        p = self.adapters / name
        p.write_text("#!/usr/bin/env bash\n" + body + "\n")
        return str(p)

    def limit_text(self, hours_ahead):
        when = datetime.fromtimestamp(time.time() + hours_ahead * H, tz=timezone.utc)
        return f"ERROR: You've hit your usage limit. try again at {when.strftime('%I:%M %p').lstrip('0')}."

    def fleet(self, *args, env):
        return subprocess.run([sys.executable, str(ROOT / "fleet.py"), *args], cwd=self.t, env=env,
                              capture_output=True, text=True, timeout=120)

    def submit(self, tid, env):
        r = self.fleet("submit", "--repo", str(self.repo), "--base", "HEAD", "--task", "edit",
                       "--work-limit", "60", "--id", tid, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)

    def status(self, tid):
        with closing(sqlite3.connect(self.home / "fleet.db")) as c:
            return c.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()[0]

    def runs(self, marker):
        return len(marker.read_text().splitlines()) if marker.exists() else 0

    def test_worker_benched_until_printed_reset(self):
        marker = self.t / "worker_runs"
        env = {**self.env, "ORCH_WORKER_CMD": self.adapter(
            "w.sh", f'echo run >> "{marker}"\necho "{self.limit_text(2)}" >&2\nexit 1')}
        self.submit("a", env)
        out = self.fleet("run", "--once", env=env)
        self.assertEqual(self.status("a"), "queued")
        self.assertEqual(self.runs(marker), 1)
        self.assertIn("until", out.stdout + out.stderr)
        time.sleep(1.5)                                   # FLEET_COOLDOWN=1 has passed
        self.fleet("run", "--once", env=env)
        self.assertEqual(self.runs(marker), 1, "re-launched before the printed reset time")

    def test_reviewer_benched_until_printed_reset(self):
        marker = self.t / "review_runs"
        env = {**self.env, "ORCH_REVIEW_CMD": self.adapter(
            "r.sh", f'echo run >> "{marker}"\necho "{self.limit_text(3)}" >&2\nexit 1')}
        self.submit("a", env)
        self.fleet("run", "--once", env=env)
        self.assertEqual(self.status("a"), "review_pending")
        time.sleep(1.5)
        self.fleet("run", "--once", env=env)
        self.assertEqual(self.runs(marker), 1)
        self.assertEqual(self.status("a"), "review_pending")

    def test_no_time_falls_back_to_cooldown(self):
        marker = self.t / "worker_runs"
        env = {**self.env, "ORCH_WORKER_CMD": self.adapter(
            "w.sh", f'echo run >> "{marker}"\necho "usage limit reached" >&2\nexit 1')}
        self.submit("a", env)
        self.fleet("run", "--once", env=env)
        self.assertEqual(self.runs(marker), 1)
        time.sleep(1.5)
        self.fleet("run", "--once", env=env)
        self.assertEqual(self.runs(marker), 2, "cooldown fallback did not expire")

    def test_unknown_printed_zone_falls_back_to_cooldown(self):
        # A printed zone this host cannot load is not read as the host's own
        # (UTC) clock: no reset time is known, so FLEET_COOLDOWN applies.
        marker = self.t / "worker_runs"
        env = {**self.env, "ORCH_WORKER_CMD": self.adapter(
            "w.sh",
            f'echo run >> "{marker}"\n'
            'echo "ERROR: You\'ve hit your usage limit. resets 7:30pm (Mars/Olympus)" >&2\n'
            'exit 1')}
        self.submit("a", env)
        self.fleet("run", "--once", env=env)
        self.assertEqual(self.runs(marker), 1)
        time.sleep(1.5)                                   # FLEET_COOLDOWN=1 has passed
        self.fleet("run", "--once", env=env)
        self.assertEqual(self.runs(marker), 2, "cooldown fallback did not expire")

    def test_clock_time_already_passed_means_tomorrow(self):
        # a printed clock time 2 minutes ago is tomorrow's reset, not an expired bench
        marker = self.t / "worker_runs"
        env = {**self.env, "ORCH_WORKER_CMD": self.adapter(
            "w.sh", f'echo run >> "{marker}"\necho "{self.limit_text(-2 / 60)}" >&2\nexit 1')}
        self.submit("a", env)
        self.fleet("run", "--once", env=env)
        time.sleep(1.5)
        self.fleet("run", "--once", env=env)
        self.assertEqual(self.runs(marker), 1)

    def test_old_flag_format_still_benches(self):
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "limit.single.flag").write_text(str(time.time()))
        marker = self.t / "worker_runs"
        env = {**self.env, "FLEET_COOLDOWN": "1200",
               "ORCH_WORKER_CMD": self.adapter("w.sh", f'echo run >> "{marker}"\necho x > "$1/f"')}
        self.submit("a", env)
        self.fleet("run", "--once", env=env)
        self.assertEqual(self.runs(marker), 0)

    def test_stderr_limit_benches_to_its_clock_time_not_stdout_prose(self):
        # Two stderr lines name the limit and print the reset; the stdout prose
        # ("please try again in 5 minutes") is model text and must not win.
        expected = next_nine_thirty_one()
        marker = self.t / "worker_runs"
        env = {**self.env, "ORCH_WORKER_CMD": self.adapter(
            "w.sh",
            f'echo run >> "{marker}"\n'
            'echo "openai.RateLimitError: Rate limit exceeded" >&2\n'
            'echo "429 Too Many Requests. try again at 9:31 PM" >&2\n'
            'echo "please try again in 5 minutes"\n'
            'exit 1')}
        self.submit("a", env)
        out = self.fleet("run", "--once", env=env)
        self.assertEqual(self.status("a"), "queued", out.stdout + out.stderr)
        until = json.loads((self.home / "limit.single.flag").read_text())["until"]
        self.assertLess(abs(until - (expected + 60)), 120,
                        "benched until %s UTC, expected about %s UTC"
                        % (time.strftime("%Y-%m-%d %H:%M", time.gmtime(until)),
                           time.strftime("%Y-%m-%d %H:%M", time.gmtime(expected + 60))))

    def test_review_verdict_beats_limit_stderr(self):
        # A reviewer that printed its verdict did its job: the non-zero exit and
        # the limit wording on stderr must not bench the provider (issue #24).
        marker = self.t / "review_runs"
        env = {**self.env, "ORCH_REVIEW_CMD": self.adapter(
            "r.sh",
            f'echo run >> "{marker}"\n'
            'echo \'{"verdict": "pass", "reason": "reads correctly"}\'\n'
            'echo "openai.RateLimitError: Rate limit exceeded" >&2\n'
            'exit 1')}
        self.submit("a", env)
        out = self.fleet("run", "--once", env=env)
        self.assertFalse((self.home / "limit.single.flag").exists(),
                         out.stdout + out.stderr)
        self.assertEqual(self.status("a"), "ready", out.stdout + out.stderr)
        self.assertEqual(self.runs(marker), 1)

    def test_worker_prose_about_limits_is_not_a_limit(self):
        env = {**self.env, "ORCH_WORKER_CMD": self.adapter(
            "w.sh",
            'echo \'The mock returns {"error": "rate limit exceeded"} in api.py\'\n'
            'echo "Rate limit handling is missing"\n'
            'echo "Rate limiter tests failed"\n'
            'echo \'  File "x.py", line 429, in f\' >&2\n'
            'exit 1')}
        self.submit("a", env)
        out = self.fleet("run", "--once", env=env)
        self.assertFalse((self.home / "limit.single.flag").exists(),
                         out.stdout + out.stderr)
        self.assertEqual(self.status("a"), "queued", out.stdout + out.stderr)

    def test_limit_still_recorded_in_ledger(self):
        env = {**self.env, "ORCH_WORKER_CMD": self.adapter(
            "w.sh", f'echo "{self.limit_text(2)}" >&2\nexit 1')}
        self.submit("a", env)
        self.fleet("run", "--once", env=env)
        with closing(sqlite3.connect(self.home / "budget.db")) as c:
            self.assertEqual(c.execute("SELECT worker FROM limits").fetchall(), [("single",)])


if __name__ == "__main__":
    unittest.main()
