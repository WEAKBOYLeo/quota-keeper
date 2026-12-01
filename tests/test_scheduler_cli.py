"""Unit tests for scheduler rendering and CLI output."""

from __future__ import annotations

import io
import json
import plistlib
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from quota_keeper import cli
from quota_keeper.config import load_config
from quota_keeper.models import PoolQuota, ProviderReport, RunSummary, WindowStatus
from quota_keeper.scheduler import render_cron_line, render_launchd_plist, render_systemd_units
from quota_keeper.state import StateStore


class SchedulerAndCliTests(unittest.TestCase):
    def test_single_provider_init_and_offline_config(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "my config.toml"
            opts = ["--config", str(path)]
            with redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main([*opts, "init", "--provider", "antigravity"]), 0)
            content = path.read_text(encoding="utf-8")
            self.assertIn("[codex]\nenabled = false", content)
            self.assertIn('model = "gpt-6-luna"', content)
            self.assertNotIn("warmup_tier", content)

            with redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main([*opts, "init", "--provider", "codex"]), 1)
            self.assertEqual(path.read_text(encoding="utf-8"), content)

            legacy_config = content.replace("[codex]\n", '[codex]\nwarmup_tier = "medium"\n')
            legacy_config = legacy_config.replace("[codex.warmup_windows]\n5h = true", "[codex.warmup_windows]\n5h = false")
            path.write_text(legacy_config + '\n[antigravity.warmup_tiers]\ngemini = "high"\n3p = "test"\n')
            output = io.StringIO()
            with mock.patch("quota_keeper.cli.QuotaRunner") as runner, redirect_stdout(output):
                self.assertEqual(cli.main(["config", *opts, "--json"]), 0)
            runner.assert_not_called()
            cfg = json.loads(output.getvalue())
            self.assertFalse(cfg["allow_unbounded_warmups"])
            self.assertEqual(cfg["token_limits"], {"5h": 50_000, "weekly": 100_000})
            self.assertEqual([pool["provider_enabled"] for pool in cfg["pools"]], [False, True, True])
            self.assertEqual(cfg["pools"][0]["warmup_windows"], {"5h": False, "weekly": True})
            tasks = [(pool["tier"], pool["target_input_tokens"], pool["target_output_tokens"]) for pool in cfg["pools"]]
            self.assertEqual(tasks, [("standard", 100, 100)] * 3)

    def test_scheduler_templates(self) -> None:
        svc, tmr = render_systemd_units(["%h/.local/bin/quota-keeper"], 5)
        self.assertIn("Type=oneshot", svc)
        self.assertIn("ExecStart=%h/.local/bin/quota-keeper check --scheduled-interval 5", svc)
        self.assertIn("OnCalendar=*-*-* *:*:00", tmr)

        plist = render_launchd_plist(["/usr/local/bin/quota-keeper"], 5, Path("/tmp/logs"))
        parsed = plistlib.loads(plist.encode())
        self.assertEqual(parsed["StartCalendarInterval"], [{"Minute": i} for i in range(60)])
        self.assertEqual(parsed["ProgramArguments"][1:], ["check", "--scheduled-interval", "5"])

        cron = render_cron_line(["quota-keeper"], 5, Path("/tmp/qk.log"))
        self.assertTrue(cron.startswith("* * * * * "))
        self.assertIn("quota-keeper check --scheduled-interval 5", cron)
        self.assertIn("/tmp/qk.cron.log", cron)

    def test_refresh_cli_validates_target_and_saves_deadline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            config_path = root / "config.toml"
            state_path = root / "state.json"
            config_path.write_text('[general]\nallow_unbounded_warmups = true\n[codex]\nmodel = ""\n')
            self.assertEqual(load_config(config_path).codex.model, "gpt-6-luna")
            args = ["refresh", "--config", str(config_path), "--state", str(state_path)]
            now = 1_800_000_000
            output = io.StringIO()
            with mock.patch("quota_keeper.cli.time.time", return_value=now), redirect_stdout(output):
                self.assertEqual(cli.main([*args, "--provider", "codex", "--hours", "1.5"]), 0)
                self.assertEqual(cli.main([*args, "--provider", "codex", "--hours", "2"]), 0)
                self.assertEqual(cli.main([*args, "--provider", "antigravity", "--pool", "3p", "--hours", "3"]), 0)
            self.assertIn("Rescheduled one warm-up for codex:codex", output.getvalue())
            self.assertEqual(StateStore(state_path).load()["refreshes"], {
                "codex:codex": now + 7200, "antigravity:3p": now + 10_800,
            })
            with redirect_stdout(output):
                self.assertEqual(cli.main(["refresh", "next", *args[1:], "--provider", "antigravity", "--pool", "3p"]), 0)
            self.assertIn("when the 5h window is next available", output.getvalue())
            self.assertEqual(StateStore(state_path).load()["refreshes"], {
                "codex:codex": now + 7200, "antigravity:3p": "next",
            })
            with redirect_stderr(io.StringIO()):
                for invalid in (["--provider", "antigravity", "--hours", "1"],
                                ["--provider", "codex", "--hours", "nan"],
                                ["--provider", "codex"],
                                ["next", "--provider", "codex", "--hours", "1"]):
                    with self.assertRaises(SystemExit) as exc:
                        cli.main([*args, *invalid])
                    self.assertEqual(exc.exception.code, 2)

    def test_cli_init_status_and_check_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.toml"
            state_path = Path(td) / "state.json"

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["--config", str(cfg_path), "init"])
            self.assertEqual(rc, 0)
            self.assertTrue(cfg_path.exists())

            now = 1_800_000_000
            fake_summary = RunSummary(
                timestamp=now,
                dry_run=True,
                reports=[
                    ProviderReport(
                        provider="codex",
                        ok=True,
                        checked_at=now,
                        binary="/usr/bin/codex",
                        pools=[
                            PoolQuota(
                                pool="codex",
                                windows=[
                                    WindowStatus(
                                        "5h",
                                        18000,
                                        1.0,
                                        0.0,
                                        None,
                                        None,
                                        idle=True,
                                        idle_reason="reset_time_unset",
                                    )
                                ],
                            )
                        ],
                    )
                ],
            )

            out = io.StringIO()
            with (
                mock.patch("quota_keeper.cli.QuotaRunner.run_status", return_value=fake_summary),
                redirect_stdout(out),
            ):
                # Test global flag before AND subcommand flag after
                rc2 = cli.main(
                    ["--config", str(cfg_path), "--state", str(state_path), "status", "--json"]
                )
            self.assertEqual(rc2, 0)
            parsed = json.loads(out.getvalue())
            self.assertTrue(parsed["ok"])
            self.assertEqual(parsed["reports"][0]["pools"][0]["windows"][0]["idle_reason"], "reset_time_unset")


if __name__ == "__main__":
    unittest.main()
