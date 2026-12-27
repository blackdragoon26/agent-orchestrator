"""Behavioral acceptance test: a reviewer's verdict is parsed even when its reason contains braces,
the JSON is pretty-printed, or chatter follows it.
Run from the repo root: python3 -m unittest -v test_verdict_parse
"""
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
from pathlib import Path

import fleet_testenv

ROOT = Path(os.getcwd())
BRACES = "regex {0,40} misses '{ ' headers and {\"a\": 1} payloads"

# A broken reject example printed next to a valid pass: the pass is only what a
# fixed answer would look like, so none of these may be read as a pass.
MALFORMED_REJECT_WITH_PASS = (
    '{"verdict": "reject", "reason": "line1\nline2"}\n{"verdict": "pass"}',
    '{"verdict": "reject", "reason": "bad "quote""}\n{"verdict": "pass"}',
    '{"verdict": "reject", "reason": "bad"\n{"verdict": "pass"}',
    "{'verdict': 'reject', 'reason': 'bad'}\n{\"verdict\": \"pass\"}",
    '{"verdict": "reject", "reason": "bad",}\n{"verdict": "pass"}',
)
# A verdict value outside pass/reject, next to a pass, is not a pass either.
NON_CANONICAL_WITH_PASS = (
    '{"verdict": "rejected", "reason": "x"}\n{"verdict": "pass"}',
    '{"verdict": "fail"}\n{"verdict": "pass"}',
    '{"verdict": "failed"}\n{"verdict": "pass"}',
    '{"verdict": "no"}\n{"verdict": "pass"}',
    '{"verdict": "error"}\n{"verdict": "pass"}',
    '{"verdict": "retry"}\n{"verdict": "pass"}',
    '{"verdict": "maybe"}\n{"verdict": "pass"}',
    '{"verdict": "escalate", "reason": "cannot judge"}\n{"verdict": "pass"}',
)
# A pass that carries another verdict inside itself, however deeply: in a list
# of dicts, in a list of lists, and under a sibling key a duplicate overwrites.
NESTED_PASS_OBJECTS = (
    '{"verdict":"pass","findings":[{"detail":{"verdict":"reject"}}]}',
    '{"verdict":"pass","x":[[{"verdict":"reject"}]]}',
    '{"verdict":"pass","findings":{"verdict":"reject"},"findings":[]}',
)
# An agreeing marker in the prose says exactly what the JSON says, so it must
# not stop a pass -- in every shape a reviewer writes one.
AGREEING_MARKERS_WITH_PASS = (
    'Verdict: pass\n{"verdict": "pass", "reason": "ok"}',
    '**Verdict:** pass\n{"verdict": "pass"}',
    'verdict = "pass"\n{"verdict": "pass"}',
    'Summary: "verdict": "pass"\n{"verdict": "pass"}',
    'Verdict: **pass**\n{"verdict": "pass"}',
    'Verdict: pass\n{"verdict": "pass"}\n{"verdict": "pass"}',
    'Verdict: **Pass**\n{"verdict": "pass"}',
    '**Verdict:** Pass\n{"verdict": "pass"}',
    '| Verdict | Pass |\n{"verdict": "pass"}',
    'Verdict: \u201cpass\u201d\n{"verdict": "pass"}',
    # A passing review's own prose says "rejected" and "error" about the code it
    # read, never about the verdict, so it keeps the pass.
    'Verdict: pass\nVerified invalid input is rejected and returns error cleanly\n'
    '{"verdict": "pass"}',
)
# A negative or non-pass marker outside the JSON still means the reviewer did
# not simply pass, however clean the JSON object is.
NEGATIVE_MARKERS_WITH_PASS = (
    'Verdict: reject\n{"verdict": "pass"}',
    '**Verdict:** reject\n{"verdict": "pass"}',
    'Verdict: fail\n{"verdict": "pass"}',
    'Verdict: no\n{"verdict": "pass"}',
    'Verdict: not pass\n{"verdict": "pass"}',
    'Verdict: escalate\n{"verdict": "pass"}',
    '"verdict": "reject"\n{"verdict": "pass"}',
    "{'verdict': 'reject'}\n{\"verdict\": \"pass\"}",
    '"verdict": "rejected"\n{"verdict": "pass"}',
    '"verdict": "fail"\n{"verdict": "pass"}',
    '"verdict": "maybe"\n{"verdict": "pass"}',
    '"verdict": "escalate"\n{"verdict": "pass"}',
    '"verdict": "retry"\n{"verdict": "pass"}',
    '"verdict": "error"\n{"verdict": "pass"}',
    '"verdict": "no"\n{"verdict": "pass"}',
    # However a reviewer spells it, quotes it or lays it out -- with markdown
    # emphasis, curly quotes, backticks, another separator, or as a bare line of
    # its own -- a negative verdict beside the pass JSON is never a pass.
    '**Verdict:** Reject\n{"verdict": "pass"}',
    '**Verdict**: Reject\n{"verdict": "pass"}',
    'Verdict: **Reject**\n{"verdict": "pass"}',
    '**Verdict:**\nReject\n{"verdict": "pass"}',
    # Underscore emphasis counts exactly like asterisks, around the label as
    # well as the value: '_' is a word character, so the label may not demand a
    # word boundary next to it.
    '__Verdict__: Reject\n{"verdict": "pass"}',
    '__Verdict:__ Reject\n{"verdict": "pass"}',
    '_Verdict_: Reject\n{"verdict": "pass"}',
    'Verdict__: reject\n{"verdict": "pass"}',
    '\u201cverdict\u201d: \u201creject\u201d\n{"verdict": "pass"}',
    '{\u201cverdict\u201d: \u201creject\u201d, \u201creason\u201d: \u201cbad\u201d}\n{"verdict": "pass"}',
    '\u2018verdict\u2019: \u2018reject\u2019\n{"verdict": "pass"}',
    'Verdict: \u201creject\u201d\n{"verdict": "pass"}',
    '`verdict`: reject\n{"verdict": "pass"}',
    'Verdict - Reject\n{"verdict": "pass"}',
    'Verdict \u2014 Reject\n{"verdict": "pass"}',
    'Verdict -> Reject\n{"verdict": "pass"}',
    'Verdict is reject\n{"verdict": "pass"}',
    'Verdict: changes requested\n{"verdict": "pass"}',
    'Verdict: needs work\n{"verdict": "pass"}',
    '| Verdict | Reject |\n{"verdict": "pass"}',
    'Decision: reject\n{"verdict": "pass"}',
    '**REJECT**\n{"verdict": "pass"}',
    '### REJECTED\n{"verdict": "pass"}',
    'Verdict: \u274c\n{"verdict": "pass"}',
)
# "no" in front of a noun is prose about the code under review -- no issues, no
# bugs, no changes needed, a no-op change -- not a verdict, so the JSON's pass
# stands.
BENIGN_NO_PROSE_WITH_PASS = (
    'Assessment: no issues found\n{"verdict": "pass"}',
    'Conclusion: no bugs\n{"verdict": "pass"}',
    'Recommendation: no changes needed\n{"verdict": "pass"}',
    'Assessment: no-op change\n{"verdict": "pass"}',
)
# A "no" that IS the verdict -- standing alone, punctuated, emphasized, in a
# table cell, or joined to a negative decision -- still stops the pass.
STANDALONE_NO_MARKERS_WITH_PASS = (
    'Verdict: no\n{"verdict": "pass"}',
    'Verdict: **NO**\n{"verdict": "pass"}',
    '| Verdict | No |\n{"verdict": "pass"}',
    'Decision: no-go\n{"verdict": "pass"}',
    'Verdict: no, missing tests\n{"verdict": "pass"}',
    'Verdict: no - missing tests\n{"verdict": "pass"}',
    'Verdict: no (see notes)\n{"verdict": "pass"}',
)
# A complete non-pass JSON object beside a complete pass is two answers, not
# one, however clean each object is: the pass must never win.
NON_PASS_JSON_BESIDE_PASS = (
    '{"verdict": "escalate"}\n{"verdict": "pass"}',
    '{"verdict": "fail"}\n{"verdict": "pass"}',
    '{"verdict": "error"}\n{"verdict": "pass"}',
    '{"verdict": "retry"}\n{"verdict": "pass"}',
)
# '_' is a word character, so a '\b' after the verdict word would refuse these:
# markdown underscore emphasis around the value counts exactly like asterisks.
UNDERSCORE_MARKERS_WITH_PASS = (
    'Verdict: __Reject__\n{"verdict": "pass"}',
    'Verdict: _fail_\n{"verdict": "pass"}',
    'Verdict: __No__\n{"verdict": "pass"}',
    'Verdict: __Error__\n{"verdict": "pass"}',
    '__REJECT__\n{"verdict": "pass"}',
)
# A negative word that closes the verdict -- standing alone, punctuated,
# emphasized, in a table cell or joined to "no" -- still stops the pass.
STANDALONE_MARKERS_WITH_PASS = (
    'Verdict: error\n{"verdict": "pass"}',
    '| Verdict | Error |\n{"verdict": "pass"}',
    'Verdict: retry\n{"verdict": "pass"}',
    'Verdict: invalid.\n{"verdict": "pass"}',
    'Verdict: **Incomplete**\n{"verdict": "pass"}',
    'Verdict: blocked \u2014 missing tests\n{"verdict": "pass"}',
    'Decision: no-go\n{"verdict": "pass"}',
    '| Verdict | No |\n{"verdict": "pass"}',
)
# The same words opening a phrase about the code are not a verdict, and neither
# is a negative phrase with no label in front of it at all.
BENIGN_PROSE_WITH_PASS = (
    'Assessment: error handling is correct\n{"verdict": "pass"}',
    'Conclusion: invalid input is handled\n{"verdict": "pass"}',
    'Assessment: retry logic looks good\n{"verdict": "pass"}',
    'Conclusion: incomplete reads are handled\n{"verdict": "pass"}',
    'Assessment: blocked paths are guarded\n{"verdict": "pass"}',
    'Assessment: failover works\n{"verdict": "pass"}',
    'Assessment: error_handling is correct\n{"verdict": "pass"}',
    'Callers do not pass None here\n{"verdict": "pass"}',
    'Access is denied for bad tokens\n{"verdict": "pass"}',
)
# A verdict word that opens a phrase about the code is still the verdict: the
# label says the reviewer is answering, so "no tests cover the new path" and
# "error in auth check" are the answer even though the phrase runs on.
PHRASE_VERDICTS_WITH_PASS = (
    'Verdict: no tests cover the new path\n{"verdict": "pass"}',
    'Verdict: error in auth check\n{"verdict": "pass"}',
    'Verdict: retry after fixing\n{"verdict": "pass"}',
    'Decision: invalid token handling\n{"verdict": "pass"}',
)
# The same reject, laid out however a reviewer lays one out: behind emphasis
# that closes the label, under a heading, behind the thumbs-down symbol, or as a
# recommendation phrased as a change request.
LAID_OUT_REJECTS_WITH_PASS = (
    '**Verdict:**\nReject: missing tests\n{"verdict": "pass"}',
    '## Verdict\n- Reject: missing tests\n{"verdict": "pass"}',
    'Verdict: \u274cReject\n{"verdict": "pass"}',
    'Recommendation: request changes\n{"verdict": "pass"}',
)
# A long run of blank lines in front of the JSON: the marker scan must stay
# linear over it instead of backtracking across the whitespace.
BLANK_PREFIX = "\n" * 20000 + "   \n" * 5000


class ParseVerdictTest(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(ROOT))
        import fleet
        self.f = importlib.reload(fleet)

    def test_cases(self):
        cases = [
            ('{"verdict":"pass"}', "pass", None),
            ('chatter\n' + json.dumps({"verdict": "reject", "reason": BRACES}), "reject", BRACES),
            (json.dumps({"verdict": "reject", "reason": BRACES}, indent=2) + "\nDone.\n", "reject", BRACES),
            ('{"verdict":"pass"}\n{"tokens": 1234, "cost": {"usd": 0.4}}\n', "pass", None),
            ('{"verdict":"reject","reason":"first"}\nthen\n{"verdict":"pass"}', "reject", "first"),
            ('```json\n{"verdict": "reject", "reason": "x } y"}\n```', "reject", "x } y"),
        ]
        for text, verdict, reason in cases:
            with self.subTest(text=text[:40]):
                got = self.f.parse_verdict(text)
                self.assertIsInstance(got, dict)
                self.assertEqual(got["verdict"], verdict)
                if reason is not None:
                    self.assertEqual(got["reason"], reason)

    def test_unparseable(self):
        for text in ("", "no json here", '{"verdict": "maybe"}', '{"tokens": 3}', '{"verdict": "pass"',
                     "{" * 50000 + "x"):
            with self.subTest(text=text[:30]):
                self.assertIsNone(self.f.parse_verdict(text))

    def test_a_broken_reject_beside_a_pass_is_not_a_pass(self):
        for text in MALFORMED_REJECT_WITH_PASS + NON_CANONICAL_WITH_PASS:
            with self.subTest(text=text[:50]):
                self.assertIsNone(self.f.parse_verdict(text))

    def test_a_duplicated_verdict_key_never_passes(self):
        self.assertIsNone(self.f.parse_verdict(
            '{"verdict": "reject", "reason": "bad", "verdict": "pass"}'))
        got = self.f.parse_verdict('{"verdict": "pass", "verdict": "reject"}')
        self.assertNotEqual(got and got["verdict"], "pass")

    def test_a_verdict_nested_inside_the_pass_object_is_not_a_pass(self):
        for text in NESTED_PASS_OBJECTS:
            with self.subTest(text=text[:50]):
                self.assertIsNone(self.f.parse_verdict(text))

    def test_two_agreeing_passes_still_pass(self):
        got = self.f.parse_verdict('{"verdict": "pass"}\n{"verdict": "pass"}')
        self.assertIsInstance(got, dict)
        self.assertEqual(got["verdict"], "pass")

    def test_an_agreeing_marker_outside_the_json_still_passes(self):
        for text in AGREEING_MARKERS_WITH_PASS:
            with self.subTest(text=text[:50]):
                got = self.f.parse_verdict(text)
                self.assertIsInstance(got, dict)
                self.assertEqual(got["verdict"], "pass")

    def test_a_non_pass_marker_outside_the_json_never_passes(self):
        for text in NEGATIVE_MARKERS_WITH_PASS:
            with self.subTest(text=text[:50]):
                self.assertIsNone(self.f.parse_verdict(text))

    def test_no_in_front_of_a_noun_keeps_the_pass(self):
        for text in BENIGN_NO_PROSE_WITH_PASS:
            with self.subTest(text=text[:50]):
                got = self.f.parse_verdict(text)
                self.assertIsInstance(got, dict)
                self.assertEqual(got["verdict"], "pass")

    def test_a_standalone_no_verdict_never_passes(self):
        for text in STANDALONE_NO_MARKERS_WITH_PASS:
            with self.subTest(text=text[:50]):
                self.assertIsNone(self.f.parse_verdict(text))

    def test_a_complete_non_pass_json_beside_a_pass_never_passes(self):
        for text in NON_PASS_JSON_BESIDE_PASS:
            with self.subTest(text=text[:50]):
                self.assertIsNone(self.f.parse_verdict(text))

    def test_underscore_emphasis_markers_beside_a_pass_never_pass(self):
        for text in UNDERSCORE_MARKERS_WITH_PASS:
            with self.subTest(text=text[:50]):
                self.assertIsNone(self.f.parse_verdict(text))

    def test_a_standalone_marker_beside_a_pass_never_passes(self):
        for text in STANDALONE_MARKERS_WITH_PASS:
            with self.subTest(text=text[:50]):
                self.assertIsNone(self.f.parse_verdict(text))

    def test_benign_prose_beside_a_pass_still_passes(self):
        for text in BENIGN_PROSE_WITH_PASS:
            with self.subTest(text=text[:50]):
                got = self.f.parse_verdict(text)
                self.assertIsInstance(got, dict)
                self.assertEqual(got["verdict"], "pass")

    def test_a_verdict_word_opening_a_phrase_still_blocks(self):
        for text in PHRASE_VERDICTS_WITH_PASS:
            with self.subTest(text=text[:50]):
                self.assertIsNone(self.f.parse_verdict(text))

    def test_a_laid_out_reject_still_blocks(self):
        for text in LAID_OUT_REJECTS_WITH_PASS:
            with self.subTest(text=text[:50]):
                self.assertIsNone(self.f.parse_verdict(text))

    def test_a_long_run_of_blank_lines_parses_quickly(self):
        start = time.monotonic()
        got = self.f.parse_verdict(BLANK_PREFIX + '{"verdict": "pass"}')
        self.assertLess(time.monotonic() - start, 1.0, "the marker scan is not linear")
        self.assertIsInstance(got, dict)
        self.assertEqual(got["verdict"], "pass")

    def test_a_clean_lone_pass_keeps_parsing(self):
        for text in ('thinking...\n{"verdict":"pass"}\nDone.\n',
                     '{"verdict":"pass"}\n{"tokens": 1234}'):
            with self.subTest(text=text[:40]):
                self.assertEqual(self.f.parse_verdict(text)["verdict"], "pass")

    def test_a_clean_lone_reject_keeps_its_empty_reason(self):
        got = self.f.parse_verdict('{"verdict": "reject"}')
        self.assertEqual(got["verdict"], "reject")
        self.assertNotIn("reason", got)

    def test_a_real_conflict_still_rejects(self):
        got = self.f.parse_verdict('{"verdict": "reject", "reason": "bad"}\n{"verdict": "pass"}')
        self.assertEqual((got["verdict"], got["reason"]), ("reject", "bad"))


class RunnerParseReviewOutputTest(unittest.TestCase):
    """runner.py's own parser: a raw_decode scan of top-level JSON values, so a
    reason full of braces, an unbalanced quote in the chatter before the JSON,
    or a nested 'verdict' can never throw the verdict away."""

    def setUp(self):
        sys.path.insert(0, str(ROOT))
        import runner
        self.parse = runner.Runner._parse_review_output

    def test_braces_inside_reason(self):
        for reason in (BRACES, "x } y", "{", "}", '{"a": 1}', '{"verdict": "pass"}'):
            with self.subTest(reason=reason):
                text = "thinking...\n" + json.dumps({"verdict": "reject", "reason": reason}) + "\nDone.\n"
                self.assertEqual(self.parse(text), ("reject", reason))

    def test_brace_in_reason_does_not_hide_a_pass(self):
        text = json.dumps({"verdict": "pass", "reason": "regex {0,40} is fine"})
        self.assertEqual(self.parse(text), ("pass", "regex {0,40} is fine"))

    def test_unbalanced_quote_in_prose_before_json(self):
        text = 'Checked 5" width\n{"verdict": "reject", "reason": "bad"}'
        self.assertEqual(self.parse(text), ("reject", "bad"))
        text = "he said \"done and then:\n{\"verdict\": \"pass\", \"reason\": \"ok\"}"
        self.assertEqual(self.parse(text), ("pass", "ok"))

    def test_nested_verdict_inside_reject_object_is_ignored(self):
        text = json.dumps({"verdict": "reject", "reason": "no",
                           "example": {"verdict": "pass"}})
        self.assertEqual(self.parse(text), ("reject", "no"))
        text = json.dumps({"verdict": "reject", "reason": "no",
                           "examples": [{"verdict": "pass"}, {"verdict": "pass"}]})
        self.assertEqual(self.parse(text), ("reject", "no"))

    def test_verdict_nested_in_a_top_level_array_is_ignored(self):
        # A top-level array decodes as one value, so a 'verdict' inside it is
        # never read as the review's verdict.
        self.assertEqual(self.parse('[{"verdict": "pass"}]')[0], "retry")
        self.assertEqual(self.parse('[{"verdict": "pass"}]\n{"verdict": "reject", "reason": "bad"}'),
                         ("reject", "bad"))

    def test_conflicting_top_level_verdicts_fail_closed_to_reject(self):
        for text in ('{"verdict": "reject", "reason": "bad"}\n{"verdict": "pass"}',
                     '{"verdict": "pass"}\n{"verdict": "reject", "reason": "bad"}',
                     '{"verdict": "pass"}\n{"verdict": "reject"}',
                     '{"verdict": "reject", "reason": "bad"}\n{"tokens": 3}\n{"verdict": "pass"}'
                     '\ntrailing prose\n'):
            with self.subTest(text=text[:40]):
                self.assertEqual(self.parse(text)[0], "reject")

    def test_multiple_objects_with_trailing_prose(self):
        text = '{"verdict": "pass", "reason": "fine"}\n{"tokens": 1234, "cost": {"usd": 0.4}}\nDone.\n'
        self.assertEqual(self.parse(text), ("pass", "fine"))
        text = '```json\n{"verdict": "reject", "reason": "x } y"}\n```\nall done\n'
        self.assertEqual(self.parse(text), ("reject", "x } y"))

    def test_escalate_still_accepted(self):
        self.assertEqual(self.parse('{"verdict":"escalate","reason":"cannot judge"}'),
                         ("escalate", "cannot judge"))

    def test_retry_when_no_valid_verdict(self):
        for text in ("", "no json here", '{"verdict": "maybe"}', '{"tokens": 3}',
                     '{"verdict": "pass"', "{" * 50000 + "x"):
            with self.subTest(text=text[:30]):
                verdict, reason = self.parse(text)
                self.assertEqual(verdict, "retry")
                self.assertTrue(reason.startswith("unparseable review output: "))

    def test_a_broken_reject_beside_a_pass_is_a_retry(self):
        for text in MALFORMED_REJECT_WITH_PASS + NON_CANONICAL_WITH_PASS:
            with self.subTest(text=text[:50]):
                self.assertEqual(self.parse(text)[0], "retry")

    def test_a_duplicated_verdict_key_never_passes(self):
        self.assertEqual(self.parse(
            '{"verdict": "reject", "reason": "bad", "verdict": "pass"}')[0], "retry")
        self.assertNotEqual(self.parse('{"verdict": "pass", "verdict": "reject"}')[0], "pass")

    def test_a_verdict_nested_inside_the_pass_object_is_a_retry(self):
        for text in NESTED_PASS_OBJECTS:
            with self.subTest(text=text[:50]):
                self.assertEqual(self.parse(text)[0], "retry")

    def test_two_agreeing_passes_pass(self):
        self.assertEqual(self.parse('{"verdict": "pass"}\n{"verdict": "pass"}'),
                         ("pass", ""))

    def test_an_agreeing_marker_outside_the_json_still_passes(self):
        for text in AGREEING_MARKERS_WITH_PASS:
            with self.subTest(text=text[:50]):
                self.assertEqual(self.parse(text)[0], "pass")

    def test_a_non_pass_marker_outside_the_json_is_a_retry(self):
        for text in NEGATIVE_MARKERS_WITH_PASS:
            with self.subTest(text=text[:50]):
                self.assertEqual(self.parse(text)[0], "retry")

    def test_no_in_front_of_a_noun_keeps_the_pass(self):
        for text in BENIGN_NO_PROSE_WITH_PASS:
            with self.subTest(text=text[:50]):
                self.assertEqual(self.parse(text)[0], "pass")

    def test_a_standalone_no_verdict_is_still_a_retry(self):
        for text in STANDALONE_NO_MARKERS_WITH_PASS:
            with self.subTest(text=text[:50]):
                self.assertEqual(self.parse(text)[0], "retry")

    def test_a_complete_non_pass_json_beside_a_pass_is_a_retry(self):
        for text in NON_PASS_JSON_BESIDE_PASS:
            with self.subTest(text=text[:50]):
                self.assertEqual(self.parse(text)[0], "retry")

    def test_underscore_emphasis_markers_beside_a_pass_are_a_retry(self):
        for text in UNDERSCORE_MARKERS_WITH_PASS:
            with self.subTest(text=text[:50]):
                self.assertEqual(self.parse(text)[0], "retry")

    def test_a_standalone_marker_beside_a_pass_is_a_retry(self):
        for text in STANDALONE_MARKERS_WITH_PASS:
            with self.subTest(text=text[:50]):
                self.assertEqual(self.parse(text)[0], "retry")

    def test_benign_prose_beside_a_pass_still_passes(self):
        for text in BENIGN_PROSE_WITH_PASS:
            with self.subTest(text=text[:50]):
                self.assertEqual(self.parse(text)[0], "pass")

    def test_a_verdict_word_opening_a_phrase_is_a_retry(self):
        for text in PHRASE_VERDICTS_WITH_PASS:
            with self.subTest(text=text[:50]):
                self.assertEqual(self.parse(text)[0], "retry")

    def test_a_laid_out_reject_is_a_retry(self):
        for text in LAID_OUT_REJECTS_WITH_PASS:
            with self.subTest(text=text[:50]):
                self.assertEqual(self.parse(text)[0], "retry")

    def test_a_long_run_of_blank_lines_parses_quickly(self):
        start = time.monotonic()
        verdict, _reason = self.parse(BLANK_PREFIX + '{"verdict": "pass"}')
        self.assertLess(time.monotonic() - start, 1.0, "the marker scan is not linear")
        self.assertEqual(verdict, "pass")

    def test_a_clean_lone_pass_keeps_parsing(self):
        self.assertEqual(self.parse('thinking...\n{"verdict":"pass"}\nDone.\n'), ("pass", ""))
        self.assertEqual(self.parse('{"verdict":"pass"}\n{"tokens": 1234}'), ("pass", ""))

    def test_a_clean_lone_reject_keeps_its_empty_reason(self):
        self.assertEqual(self.parse('{"verdict": "reject"}'), ("reject", ""))

    def test_a_real_conflict_still_names_the_conflict(self):
        self.assertEqual(self.parse('{"verdict": "reject"}\n{"verdict": "pass"}'),
                         ("reject", "conflicting verdicts in reviewer output"))


class ChatParseReviewVerdictTest(unittest.TestCase):
    """fleet_cockpit_chat.py's own parser: the same "no" marker cases as the
    other two, where a blocked pass is an error rather than a retry."""

    def setUp(self):
        sys.path.insert(0, str(ROOT))
        import fleet_cockpit_chat
        self.parse = fleet_cockpit_chat._parse_review_verdict

    def test_no_in_front_of_a_noun_keeps_the_pass(self):
        for text in BENIGN_NO_PROSE_WITH_PASS:
            with self.subTest(text=text[:50]):
                self.assertEqual(self.parse(text)[0], "pass")

    def test_a_standalone_no_verdict_is_still_an_error(self):
        for text in STANDALONE_NO_MARKERS_WITH_PASS:
            with self.subTest(text=text[:50]):
                self.assertEqual(self.parse(text)[0], "error")

    def test_a_complete_non_pass_json_beside_a_pass_is_an_error(self):
        for text in NON_PASS_JSON_BESIDE_PASS:
            with self.subTest(text=text[:50]):
                self.assertEqual(self.parse(text)[0], "error")

    def test_underscore_emphasis_markers_beside_a_pass_are_an_error(self):
        for text in UNDERSCORE_MARKERS_WITH_PASS:
            with self.subTest(text=text[:50]):
                self.assertEqual(self.parse(text)[0], "error")

    def test_a_standalone_marker_beside_a_pass_is_an_error(self):
        for text in STANDALONE_MARKERS_WITH_PASS:
            with self.subTest(text=text[:50]):
                self.assertEqual(self.parse(text)[0], "error")

    def test_benign_prose_beside_a_pass_still_passes(self):
        for text in BENIGN_PROSE_WITH_PASS:
            with self.subTest(text=text[:50]):
                self.assertEqual(self.parse(text)[0], "pass")

    def test_a_verdict_word_opening_a_phrase_is_an_error(self):
        for text in PHRASE_VERDICTS_WITH_PASS:
            with self.subTest(text=text[:50]):
                self.assertEqual(self.parse(text)[0], "error")

    def test_a_laid_out_reject_is_an_error(self):
        for text in LAID_OUT_REJECTS_WITH_PASS:
            with self.subTest(text=text[:50]):
                self.assertEqual(self.parse(text)[0], "error")

    def test_a_long_run_of_blank_lines_parses_quickly(self):
        start = time.monotonic()
        verdict, _reason = self.parse(BLANK_PREFIX + '{"verdict": "pass"}')
        self.assertLess(time.monotonic() - start, 1.0, "the marker scan is not linear")
        self.assertEqual(verdict, "pass")


class AllPassesCleanTest(unittest.TestCase):
    """_all_passes_clean is self-enforcing in all three: whatever a caller
    collected, a list with any non-pass object in it -- or no object at all --
    is never clean."""

    def setUp(self):
        sys.path.insert(0, str(ROOT))
        import fleet
        import fleet_cockpit_chat
        import runner
        self.modules = {"fleet": fleet, "runner": runner,
                        "fleet_cockpit_chat": fleet_cockpit_chat}

    def test_a_non_pass_object_is_never_clean(self):
        for name, module in self.modules.items():
            for verdict in ("reject", "fail", "error", "retry", "escalate", ""):
                with self.subTest(module=name, verdict=verdict):
                    text = '{"verdict": "pass"}\n{"verdict": "%s"}' % verdict
                    found = [(module._VerdictObject([("verdict", "pass")]), 0, 18),
                             (module._VerdictObject([("verdict", verdict)]), 19, len(text))]
                    self.assertFalse(module._all_passes_clean(found, text))

    def test_an_empty_found_is_never_clean(self):
        for name, module in self.modules.items():
            with self.subTest(module=name):
                self.assertFalse(module._all_passes_clean([], '{"verdict": "pass"}'))

    def test_a_lone_clean_pass_is_clean(self):
        for name, module in self.modules.items():
            with self.subTest(module=name):
                text = 'Verdict: pass\n{"verdict": "pass"}'
                found = [(module._VerdictObject([("verdict", "pass")]), 14, len(text))]
                self.assertTrue(module._all_passes_clean(found, text))


class EndToEndTest(unittest.TestCase):
    def test_reason_with_braces_rejects_instead_of_retrying(self):
        with tempfile.TemporaryDirectory(prefix="verdict-") as d:
            t = Path(d).resolve()
            home, repo = t / "home", t / "repo"
            (t / "wt").mkdir()
            excl = t / "exclusions.json"
            excl.write_text(json.dumps({"paths": [], "processes": [], "placeholders": []}))
            review = t / "review.sh"
            out = t / "review_output.txt"
            out.write_text("thinking...\n" + json.dumps({"verdict": "reject", "reason": BRACES}) + "\nDone.\n")
            review.write_text(f"#!/usr/bin/env bash\ncat '{out}'\n")
            env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k != "BASH_ENV"}
            env.update(FLEET_HOME=str(home), FLEET_EXCLUSIONS=str(excl), TMPDIR=str(t / "wt"),
                       ORCH_WORKER_CMD=str(ROOT / "workers" / "stub_worker.sh"), ORCH_REVIEW_CMD=str(review),
                       GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                       GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                       GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
            env = fleet_testenv.guard(t, env)
            repo.mkdir()
            for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "seed"]):
                subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True)
            run = lambda *a: subprocess.run([sys.executable, str(ROOT / "fleet.py"), *a], cwd=t, env=env,
                                            capture_output=True, text=True, timeout=120)
            r = run("submit", "--repo", str(repo), "--base", "HEAD", "--task", "edit", "--id", "v1",
                    "--work-limit", "60")
            self.assertEqual(r.returncode, 0, r.stderr)
            run("run", "--once")
            with closing(sqlite3.connect(home / "fleet.db")) as c:
                verdicts = [json.loads(v) for (v,) in c.execute(
                    "SELECT verdict FROM attempts WHERE task_id='v1' AND kind='review' AND verdict IS NOT NULL")]
            self.assertTrue(verdicts, "no review verdict recorded")
            self.assertEqual(verdicts[0]["verdict"], "reject")
            self.assertEqual(verdicts[0]["reason"], BRACES)
            self.assertFalse(fleet_testenv.real_cli_called(t))


if __name__ == "__main__":
    unittest.main()
