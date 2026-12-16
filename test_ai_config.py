"""Tests for fleet_ai_config: the provider/model catalog and the role settings.

Run from the repo root: python3 -m unittest -v test_ai_config
"""
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

import fleet_ai_config as ai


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
                          "model": "Gemini 4 Neon (High)", "effort": "high"})
        self.assertEqual(settings["defaults"]["worker"],
                         {"provider": "vibe",
                          "model": "deepseek-v4-1-flash-1017", "effort": "high"})
        self.assertEqual(settings["defaults"]["critic"],
                         {"provider": "claude", "model": "sonnet",
                          "effort": "medium"})
        self.assertEqual(settings["projects"], {})

    def test_mistral_can_serve_every_role_and_is_the_fallback(self):
        catalog = ai.load_catalog()
        for role in ai.ROLES:
            self.assertIn(ai.FALLBACK["provider"], ai.providers_for(catalog, role))
            self.assertIn(ai.FALLBACK["model"],
                          ai.models_for(catalog, ai.FALLBACK["provider"], role))
            resolved = ai.validate_role(ai.FALLBACK, role, catalog)
            self.assertEqual(resolved["model"], "mistral-large-4-0")

    def test_claude_is_a_critic_only(self):
        catalog = ai.load_catalog()
        self.assertEqual(ai.models_for(catalog, "claude", "worker"), [])
        self.assertEqual(ai.models_for(catalog, "claude", "boss"), [])
        self.assertEqual(ai.models_for(catalog, "claude", "critic"),
                         ["sonnet", "haiku", "opus"])

    def test_gemini_models_take_no_effort_flag(self):
        catalog = ai.load_catalog()
        self.assertFalse(ai.supports_effort_flag(
            catalog, "agy", "Gemini 4 Neon (High)"))
        self.assertTrue(ai.supports_effort_flag(
            catalog, "vibe", "deepseek-v4-1-flash-1017"))
        self.assertTrue(ai.supports_effort_flag(catalog, "claude", "sonnet"))
        self.assertEqual(ai.efforts_for(catalog, "agy", "Gemini 4 Neon (High)"),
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
            ai.validate_role({"provider": "agy", "model": "Gemini 4 Neon (High)",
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


if __name__ == "__main__":
    unittest.main()
