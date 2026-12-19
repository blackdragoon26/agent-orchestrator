"""Tests for fleet_ai_config: the provider/model catalog and the role settings.

Run from the repo root: python3 -m unittest -v test_ai_config
"""
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

import importlib.util

import fleet_ai_config as ai


class RunawayBudgetTest(unittest.TestCase):
    """The default runaway guard's token budget: NEW tokens (output plus
    uncached input) scaled with the model's context window, with a floor and a
    ceiling, and an unknown model on the floor rather than unbounded."""

    def test_the_default_scales_with_the_context_window(self):
        # 4 x the window, clamped to [floor, ceiling]
        self.assertEqual(ai.runaway_token_budget(1048576), 4194304)
        self.assertEqual(ai.runaway_token_budget(2000000), 8000000)
        self.assertEqual(ai.runaway_token_budget(8000000),
                         ai.RUNAWAY_TOKEN_CEILING)
        self.assertEqual(ai.runaway_token_budget(100000000),
                         ai.RUNAWAY_TOKEN_CEILING)
        # a small window is floored at the old flat budget, never below it
        for window in (200000, 262144, 131072, 4096, 1):
            with self.subTest(window=window):
                self.assertEqual(ai.runaway_token_budget(window),
                                 ai.RUNAWAY_TOKEN_FLOOR)
        self.assertEqual(ai.RUNAWAY_TOKEN_FLOOR, 2000000)
        self.assertEqual(ai.RUNAWAY_TOKEN_MULTIPLIER, 4)
        self.assertEqual(ai.RUNAWAY_TOKEN_CEILING, 16000000)

    def test_an_unknown_context_falls_back_to_the_safe_default(self):
        for window in (None, 0, -1, "", "lots", [], {}, True):
            with self.subTest(window=window):
                self.assertEqual(ai.runaway_token_budget(window),
                                 ai.RUNAWAY_TOKEN_FLOOR)
        self.assertEqual(ai.DEFAULT_CONTEXT_WINDOW, 131072)

    def test_a_role_gets_its_models_budget(self):
        catalog = ai.load_catalog()
        long_context = {"provider": "vibe", "model": "deepseek-v4-1-flash-1017"}
        self.assertEqual(ai.runaway_tokens_for(long_context, catalog), 4194304)
        # the short-provider alias resolves too
        self.assertEqual(ai.runaway_tokens_for(
            {"provider": "agy", "model": "Gemini Neon (High)"}, catalog), 4194304)
        # a 200k model is under the floor
        self.assertEqual(ai.runaway_tokens_for(
            {"provider": "claude", "model": "sonnet"}, catalog), 2000000)
        # an unknown model, an unknown provider, a role with no model at all
        for role in ({"provider": "vibe", "model": "nope"},
                     {"provider": "nope", "model": "nope"},
                     {"provider": "vibe"}, {}, None, "nope", 5):
            with self.subTest(role=role):
                self.assertEqual(ai.runaway_tokens_for(role, catalog), 2000000)

    def test_an_overlay_only_model_with_a_small_window_still_gets_the_floor(self):
        tmp = tempfile.TemporaryDirectory(prefix="aiset-")
        self.addCleanup(tmp.cleanup)
        overlay = {"vibe": {"models": {"tiny": {"context_window": 32768,
                                                "roles": ["worker"]}}}}
        Path(ai.catalog_path(tmp.name)).write_text(json.dumps(overlay),
                                                   encoding="utf-8")
        catalog = ai.load_catalog(tmp.name)
        self.assertEqual(ai.runaway_tokens_for({"provider": "vibe",
                                                "model": "tiny"}, catalog), 2000000)

    def test_the_worker_loop_carries_the_same_scale(self):
        """workers/_vibe_loop.py runs under `python3 -I` and cannot import this
        module, so it keeps its own copy of the four numbers: they must agree,
        or a worker and the cockpit would guard the same run differently."""
        loop = _load_worker_loop()
        self.assertEqual(loop.RUNAWAY_TOKEN_MULTIPLIER,
                         ai.RUNAWAY_TOKEN_MULTIPLIER)
        self.assertEqual(loop.RUNAWAY_TOKEN_FLOOR, ai.RUNAWAY_TOKEN_FLOOR)
        self.assertEqual(loop.RUNAWAY_TOKEN_CEILING, ai.RUNAWAY_TOKEN_CEILING)
        self.assertEqual(loop.DEFAULT_CONTEXT_TOKENS, ai.DEFAULT_CONTEXT_WINDOW)
        for window in (None, 0, 4096, 131072, 200000, 262144, 1048576, 8000000):
            with self.subTest(window=window):
                self.assertEqual(loop.runaway_budget(window),
                                 ai.runaway_token_budget(window))


def _load_worker_loop():
    """workers/_vibe_loop.py, imported by path (it is not on sys.path)."""
    spec = importlib.util.spec_from_file_location(
        "vibe_loop_for_ai_config", Path(__file__).resolve().parent
        / "workers" / "_vibe_loop.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class CatalogTest(unittest.TestCase):
    def test_the_built_in_catalog_covers_every_role(self):
        catalog = ai.load_catalog()
        for role in ai.ROLES:
            self.assertTrue(ai.providers_for(catalog, role), role)
        # the three defaults come from the catalog itself
        for role, triple in ai.DEFAULT_SETTINGS.items():
            self.assertEqual(
                ai.validate_role(triple, role, catalog), triple, role)

    def test_the_starting_defaults_are_the_ones_proven_on_vivobook(self):
        settings = ai.default_settings()
        # the boss runs on Antigravity, under the name runners advertise
        # ("antigravity"); "agy" is the CLI's own name and an accepted alias
        self.assertEqual(settings["defaults"]["boss"],
                         {"provider": "antigravity",
                          "model": "Gemini Neon (High)", "effort": "high"})
        self.assertEqual(settings["defaults"]["worker"],
                         {"provider": "vibe",
                          "model": "deepseek-v4-1-flash-1017", "effort": "high"})
        self.assertEqual(settings["defaults"]["critic"],
                         {"provider": "claude", "model": "sonnet",
                          "effort": "medium"})
        self.assertEqual(settings["projects"], {})

    def test_every_built_in_model_records_its_real_context_window(self):
        """The usage strip divides the session's context by this figure, so a
        missing one would leave the bar at ``?`` for a model we do know."""
        catalog = ai.load_catalog()
        expected = {
            "antigravity": {"Gemini Neon (High)": 1048576,
                            "Gemini Neon (XHigh)": 1048576,
                            "Gemini 4 Carbon (High)": 1048576,
                            "Gemini 4 Hydrogen (High)": 1048576,
                            "Orchestrator (Neon)": 1048576},
            "vibe": {"deepseek-v4-1-flash-1017": 1048576,
                     "mistral-large-4-0": 1048576,
                     "mistral-medium-latest": 262144,
                     "zai-glm-5-3": 1048576,
                     "zai-glm-5-3-flash": 1048576},
            "claude": {"sonnet": 200000, "haiku": 200000, "opus": 200000},
        }
        for provider, models in expected.items():
            with self.subTest(provider=provider):
                for model, window in models.items():
                    self.assertEqual(ai.context_window(catalog, provider, model),
                                     window, model)
                # every built-in model has one: no gaps to render as "?"
                for model in catalog[provider]["models"]:
                    self.assertGreater(ai.context_window(catalog, provider, model),
                                       0, model)

    def test_context_window_follows_the_short_provider_name(self):
        catalog = ai.load_catalog()
        self.assertEqual(ai.context_window(catalog, "agy", "Gemini Neon (High)"),
                         1048576)
        self.assertEqual(ai.context_window(catalog, "antigravity",
                                           "Gemini Neon (High)"), 1048576)
        # unknown provider/model: zero, which the server reports as null
        self.assertEqual(ai.context_window(catalog, "vibe", "nope"), 0)
        self.assertEqual(ai.context_window(catalog, "nope", "nope"), 0)

    def test_mistral_can_serve_every_role_and_is_the_fallback(self):
        catalog = ai.load_catalog()
        for role in ai.ROLES:
            self.assertIn(ai.FALLBACK["provider"], ai.providers_for(catalog, role))
            self.assertIn(ai.FALLBACK["model"],
                          ai.models_for(catalog, ai.FALLBACK["provider"], role))
            resolved = ai.validate_role(ai.FALLBACK, role, catalog)
            self.assertEqual(resolved["model"], "mistral-large-4-0")

    def test_claude_plans_and_reviews_but_never_writes(self):
        catalog = ai.load_catalog()
        self.assertEqual(ai.models_for(catalog, "claude", "worker"), [])
        # a project may put its planner boss on Claude: sonnet and opus only
        self.assertEqual(ai.models_for(catalog, "claude", "boss"),
                         ["sonnet", "opus"])
        self.assertEqual(ai.models_for(catalog, "claude", "critic"),
                         ["sonnet", "haiku", "opus"])
        # the boss row carries the effort levels the CLI really takes
        for model in ("sonnet", "opus"):
            self.assertEqual(ai.efforts_for(catalog, "claude", model),
                             ["low", "medium", "high", "max"])
            self.assertTrue(ai.supports_effort_flag(catalog, "claude", model))
            resolved = ai.validate_role({"provider": "claude", "model": model,
                                         "effort": "high"}, "boss", catalog)
            self.assertEqual(resolved, {"provider": "claude", "model": model,
                                        "effort": "high"})
        # haiku stays light: it is a critic, never a planner
        with self.assertRaises(ai.SettingsError):
            ai.validate_role({"provider": "claude", "model": "haiku"}, "boss", catalog)
        # and no Claude model may ever be the worker
        with self.assertRaises(ai.SettingsError):
            ai.validate_role({"provider": "claude", "model": "opus"}, "worker", catalog)

    def test_gemini_models_take_no_effort_flag(self):
        catalog = ai.load_catalog()
        self.assertFalse(ai.supports_effort_flag(
            catalog, "agy", "Gemini Neon (High)"))
        self.assertTrue(ai.supports_effort_flag(
            catalog, "vibe", "deepseek-v4-1-flash-1017"))
        self.assertTrue(ai.supports_effort_flag(catalog, "claude", "sonnet"))
        self.assertEqual(ai.efforts_for(catalog, "agy", "Gemini Neon (High)"),
                         ["high"])
        self.assertEqual(ai.context_window(catalog, "vibe", "mistral-large-4-0"),
                         1048576)

    def test_one_entry_in_the_overlay_adds_a_model(self):
        tmp = tempfile.TemporaryDirectory(prefix="aicat-")
        self.addCleanup(tmp.cleanup)
        home = tmp.name
        overlay = {
            "vibe": {"models": {"devstral-next": {
                "context_window": 200000, "roles": ["worker"],
                "efforts": ["low", "high"], "supports_effort_flag": True}}}
        }
        Path(ai.catalog_path(home)).write_text(json.dumps(overlay), encoding="utf-8")
        catalog = ai.load_catalog(home)
        self.assertEqual(ai.models_for(catalog, "vibe", "worker"),
                         ["deepseek-v4-1-flash-1017", "mistral-large-4-0",
                          "mistral-medium-latest", "zai-glm-5-3",
                          "zai-glm-5-3-flash", "devstral-next"])
        # the built-in entries are still there
        self.assertIn("mistral-large-4-0", catalog["vibe"]["models"])
        # and the new one resolves
        resolved = ai.validate_role({"provider": "vibe", "model": "devstral-next",
                                     "effort": "high"}, "worker", catalog)
        self.assertEqual(resolved["effort"], "high")
        self.assertEqual(ai.models_for(catalog, "vibe", "critic").count(
            "devstral-next"), 0)

    def test_an_overlay_can_add_a_whole_provider(self):
        tmp = tempfile.TemporaryDirectory(prefix="aicat-")
        self.addCleanup(tmp.cleanup)
        overlay = {"local": {"label": "Local", "models": {
            "qwen-local": {"context_window": 32768, "roles": ["critic"],
                           "efforts": ["low"]}}}}
        Path(ai.catalog_path(tmp.name)).write_text(json.dumps(overlay),
                                                   encoding="utf-8")
        catalog = ai.load_catalog(tmp.name)
        self.assertEqual(ai.models_for(catalog, "local", "critic"), ["qwen-local"])
        self.assertEqual(catalog["local"]["label"], "Local")

    def test_a_broken_overlay_is_ignored_not_fatal(self):
        tmp = tempfile.TemporaryDirectory(prefix="aicat-")
        self.addCleanup(tmp.cleanup)
        Path(ai.catalog_path(tmp.name)).write_text("{not json", encoding="utf-8")
        catalog = ai.load_catalog(tmp.name)
        self.assertIn("vibe", catalog)
        Path(ai.catalog_path(tmp.name)).write_text(
            json.dumps({"vibe": {"models": {"x": {"roles": ["nope"]}}}}),
            encoding="utf-8")
        self.assertIn("vibe", ai.load_catalog(tmp.name))


class ValidationTest(unittest.TestCase):
    def setUp(self):
        self.catalog = ai.load_catalog()

    def test_unknown_provider_model_role_and_effort_are_refused(self):
        cases = [
            ({"provider": "nope", "model": "x", "effort": "high"}, "boss"),
            ({"provider": "vibe", "model": "nope", "effort": "high"}, "boss"),
            ({"provider": "vibe", "model": "mistral-large-4-0", "effort": "nope"}, "boss"),
            ({"provider": "vibe", "model": "mistral-large-4-0", "effort": "high"}, "nope"),
            ({"provider": "claude", "model": "sonnet", "effort": "medium"}, "worker"),
        ]
        for entry, role in cases:
            with self.assertRaises(ai.SettingsError, msg=(entry, role)):
                ai.validate_role(entry, role, self.catalog)

    def test_unknown_keys_are_refused(self):
        with self.assertRaises(ai.SettingsError):
            ai.validate_role({"provider": "vibe", "model": "mistral-large-4-0",
                              "effort": "high", "extra": 1}, "boss", self.catalog)
        with self.assertRaises(ai.SettingsError):
            ai.validate_settings({"defaults": ai.default_settings()["defaults"],
                                  "projects": {}, "extra": 1}, self.catalog)
        with self.assertRaises(ai.SettingsError):
            ai.validate_settings({"defaults": {"boss": ai.DEFAULT_SETTINGS["boss"]}},
                                 self.catalog)

    def test_a_model_that_locks_its_effort_rejects_another(self):
        with self.assertRaises(ai.SettingsError):
            ai.validate_role({"provider": "agy", "model": "Gemini Neon (High)",
                              "effort": "low"}, "boss", self.catalog)


class SettingsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="aiset-")
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        self.catalog = ai.load_catalog(self.home)

    def test_missing_file_reads_as_the_defaults(self):
        self.assertEqual(ai.load_settings(self.home, self.catalog),
                         ai.default_settings())

    def test_corrupt_file_reads_as_the_defaults(self):
        Path(ai.settings_path(self.home)).write_text("{oops", encoding="utf-8")
        self.assertEqual(ai.load_settings(self.home, self.catalog),
                         ai.default_settings())
        Path(ai.settings_path(self.home)).write_text(
            json.dumps({"defaults": {"boss": {"provider": "nope"}}}),
            encoding="utf-8")
        self.assertEqual(ai.load_settings(self.home, self.catalog),
                         ai.default_settings())

    def test_saving_is_atomic_and_private(self):
        settings = ai.default_settings()
        settings["defaults"]["boss"] = {"provider": "vibe",
                                        "model": "mistral-large-4-0",
                                        "effort": "high"}
        saved = ai.save_settings(self.home, settings, self.catalog)
        self.assertEqual(saved["defaults"]["boss"]["model"], "mistral-large-4-0")
        path = ai.settings_path(self.home)
        mode = stat.S_IMODE(os.stat(path).st_mode)
        self.assertEqual(mode, 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.home).st_mode), 0o700)
        self.assertEqual(ai.load_settings(self.home, self.catalog), saved)
        # no temporary file is left behind beside it
        self.assertEqual([name for name in os.listdir(self.home)
                          if name.startswith(".ai_settings")], [])

    def test_a_rejected_document_writes_nothing(self):
        before = ai.load_settings(self.home, self.catalog)
        with self.assertRaises(ai.SettingsError):
            ai.save_settings(self.home, {"defaults": {
                "boss": {"provider": "vibe", "model": "nope", "effort": "high"},
                "worker": ai.DEFAULT_SETTINGS["worker"],
                "critic": ai.DEFAULT_SETTINGS["critic"]}}, self.catalog)
        self.assertFalse(os.path.exists(ai.settings_path(self.home)))
        self.assertEqual(ai.load_settings(self.home, self.catalog), before)

    def test_a_project_override_wins_over_the_global_default(self):
        settings = ai.default_settings()
        settings["projects"] = {"neon-site": {"critic": {
            "provider": "vibe", "model": "mistral-large-4-0", "effort": "high"}}}
        settings = ai.save_settings(self.home, settings, self.catalog)
        self.assertEqual(
            ai.resolve_role(settings, "critic", project="neon-site",
                            catalog=self.catalog),
            {"provider": "vibe", "model": "mistral-large-4-0", "effort": "high"})
        # every other role and project keeps the global setting
        self.assertEqual(
            ai.resolve_role(settings, "critic", catalog=self.catalog)["provider"],
            "claude")
        self.assertEqual(
            ai.resolve_role(settings, "critic", project="other",
                            catalog=self.catalog)["provider"], "claude")

    def test_effective_lists_every_role_for_one_scope(self):
        settings = ai.default_settings()
        settings["projects"] = {"p": {"boss": {
            "provider": "vibe", "model": "mistral-large-4-0", "effort": "low"}}}
        self.assertEqual(
            ai.effective(settings, self.catalog)["boss"]["provider"], "antigravity")
        scoped = ai.effective(settings, self.catalog, project="p")
        self.assertEqual(scoped["boss"],
                         {"provider": "vibe", "model": "mistral-large-4-0",
                          "effort": "low"})
        self.assertEqual(scoped["worker"]["model"], "deepseek-v4-1-flash-1017")
        self.assertEqual(set(scoped), set(ai.ROLES))

    def test_the_fallback_note_is_one_plain_line(self):
        note = ai.fallback_note("boss", "agy", "mistral-large-4-0")
        self.assertIn("agy", note)
        self.assertIn("mistral-large-4-0", note)
        self.assertIn("Mistral", note)
        self.assertNotIn("\n", note)
        self.assertTrue(note.endswith("reply."))
        self.assertTrue(ai.fallback_note("worker", "claude", "mistral-large-4-0")
                        .endswith("worker."))


class QuotaTest(unittest.TestCase):
    """The honest per-provider quota map of the usage strip: a figure only when
    a real source exposes one, "not available" (None) otherwise."""

    def test_no_probe_reports_not_available_for_every_provider(self):
        self.assertEqual(ai.provider_quotas(),
                         {"agy": None, "vibe": None, "claude": None})
        self.assertEqual(list(ai.provider_quotas()), list(ai.QUOTA_PROVIDERS))

    def test_a_probe_reports_exactly_what_it_exposes(self):
        def probe(provider):
            return {"agy": "68% left", "vibe": 0.42}.get(provider)

        self.assertEqual(ai.provider_quotas(probe),
                         {"agy": "68% left", "vibe": "42%", "claude": None})
        # a provider the probe does not answer for stays "not available"
        self.assertEqual(ai.provider_quotas(probe, ("claude",)),
                         {"claude": None})

    def test_a_probe_that_raises_or_answers_junk_is_not_available(self):
        def raising(provider):
            raise RuntimeError("the CLI has no quota command")

        self.assertEqual(ai.provider_quotas(raising),
                         {"agy": None, "vibe": None, "claude": None})
        for junk in (None, "", "   ", True, False, 5, -1, 2.5, float("nan"),
                     float("inf"), [0.5], {"left": 3}):
            with self.subTest(junk=junk):
                self.assertEqual(ai.quota_text(junk), None)

    def test_quota_text_keeps_a_real_string_verbatim(self):
        self.assertEqual(ai.quota_text("68% left"), "68% left")
        self.assertEqual(ai.quota_text("  12 requests  "), "12 requests")
        self.assertEqual(ai.quota_text(0.68), "68%")
        self.assertEqual(ai.quota_text(0), "0%")
        self.assertEqual(ai.quota_text(1), "100%")
        self.assertEqual(ai.quota_text(1.0), "100%")

    def test_quota_text_never_carries_a_newline_or_a_control_character(self):
        # The strip is one line: a probe that answers with a newline, a tab or
        # an escape sequence must not push it onto a second line.
        self.assertEqual(ai.quota_text("68%\nleft"), "68% left")
        self.assertEqual(ai.quota_text("12\trequests\n\nleft"), "12 requests left")
        self.assertEqual(ai.quota_text("68%\r\nleft"), "68% left")
        self.assertEqual(ai.quota_text("68% \x1b[31mleft\x1b[0m"), "68% [31mleft [0m")
        self.assertEqual(ai.quota_text("\n\t "), None)

    def test_short_provider_names(self):
        self.assertEqual(ai.short_provider("antigravity"), "agy")
        self.assertEqual(ai.short_provider("agy"), "agy")
        self.assertEqual(ai.short_provider("vibe"), "vibe")
        self.assertEqual(ai.short_provider("claude"), "claude")



class ReadOnlyPlannerTest(unittest.TestCase):
    """Claude is a project's planner; the pinned admin boss stays on Neon."""

    def test_claude_is_the_one_read_only_planner(self):
        self.assertTrue(ai.is_read_only_planner("claude"))
        for acting in ("antigravity", "agy", "vibe"):
            self.assertFalse(ai.is_read_only_planner(acting), acting)
        self.assertEqual(ai.READ_ONLY_PLANNER_PROVIDERS, ("claude",))

    def test_the_admin_boss_never_runs_on_a_planner(self):
        catalog = ai.load_catalog()
        planner = {"provider": "claude", "model": "opus", "effort": "high"}
        self.assertEqual(ai.admin_boss_role(planner, catalog), ai.ADMIN_BOSS)
        self.assertEqual(ai.admin_boss_role(planner, catalog)["provider"],
                         "antigravity")
        self.assertEqual(ai.admin_boss_role(planner, catalog)["model"],
                         "Gemini Neon (High)")
        # a provider that can act is left exactly as it was
        for acting in ({"provider": "antigravity", "model": "Gemini Neon (High)",
                        "effort": "high"},
                       {"provider": "vibe", "model": "mistral-large-4-0",
                        "effort": "high"}):
            self.assertEqual(ai.admin_boss_role(acting, catalog), acting)
        self.assertIsNone(ai.admin_boss_role(None, catalog))

    def test_a_project_puts_its_own_boss_on_claude_and_leaves_the_rest(self):
        tmp = tempfile.TemporaryDirectory(prefix="aiplan-")
        self.addCleanup(tmp.cleanup)
        catalog = ai.load_catalog()
        settings = ai.default_settings()
        settings["projects"] = {"sandbox": {"boss": {
            "provider": "claude", "model": "opus", "effort": "high"}}}
        settings = ai.save_settings(tmp.name, settings, catalog)
        self.assertEqual(
            ai.resolve_role(settings, "boss", project="sandbox", catalog=catalog),
            {"provider": "claude", "model": "opus", "effort": "high"})
        # the global boss -- and so the admin project -- is still Neon
        self.assertEqual(
            ai.resolve_role(settings, "boss", project="agent-orchestrator",
                            catalog=catalog),
            ai.DEFAULT_SETTINGS["boss"])
        self.assertEqual(ai.resolve_role(settings, "boss", catalog=catalog),
                         ai.DEFAULT_SETTINGS["boss"])
        # the admin conversation's own role is protected from the override
        override = ai.resolve_role(settings, "boss", project="sandbox",
                                   catalog=catalog)
        self.assertEqual(ai.admin_boss_role(override, catalog),
                         ai.DEFAULT_SETTINGS["boss"])
        # the worker and critic of that project are untouched too
        self.assertEqual(
            ai.resolve_role(settings, "worker", project="sandbox", catalog=catalog),
            ai.DEFAULT_SETTINGS["worker"])


if __name__ == "__main__":
    unittest.main()
