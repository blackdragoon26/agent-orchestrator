import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

import fleet_queue_cli

ROOT = Path(__file__).resolve().parent


class TestFleetTuiCli(unittest.TestCase):
    def test_parser_accepts_tui_subcommand_and_flags(self):
        parser = fleet_queue_cli.build_parser()
        args = parser.parse_args(["tui", "--project", "agent-orchestrator", "--refresh", "1.5", "--ascii"])
        self.assertEqual(args.cmd, "tui")
        self.assertEqual(args.project, "agent-orchestrator")
        self.assertAlmostEqual(args.refresh, 1.5)
        self.assertTrue(args.ascii)

    def test_tui_subcommand_invokes_fleet_tui_or_reports_missing_textual(self):
        fake_mod = mock.MagicMock()
        fake_mod.run_tui.return_value = 0
        with mock.patch.dict(sys.modules, {"fleet_tui": fake_mod,
                                             "textual": mock.MagicMock()}):
            rc = fleet_queue_cli._cmd_tui(
                fleet_queue_cli.build_parser().parse_args(["tui", "--project", "all", "--refresh", "2.0"]),
                client=mock.MagicMock(),
                projects_file="/tmp/projects.json",
                settings=mock.MagicMock(url="http://127.0.0.1:8787", token_file="/tmp/tok", projects_file="/tmp/projects.json"),
            )
        self.assertEqual(rc, 0)
        fake_mod.run_tui.assert_called_once()

    def test_bin_fleet_script_is_executable_and_checks_tui_venv(self):
        launcher = ROOT / "bin" / "fleet"
        self.assertTrue(os.access(launcher, os.X_OK), "bin/fleet must remain executable")
        text = launcher.read_text(encoding="utf-8")
        self.assertIn("fleet-tui-venv", text)


if __name__ == "__main__":
    unittest.main()
